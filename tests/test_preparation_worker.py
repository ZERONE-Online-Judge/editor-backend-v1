import base64
import copy
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from app import core_judge, preparation_rpc, prepared_judging
from app.config import get_settings
from app.db import PreparedWarm, SessionLocal
from app.execution_protocol import FORMAT
from app.jobs import JobOptions, public_execution
from app.judge_catalog import bundle_profile
from app.preparation_worker import BuildCache, validate_tool
from app.sandbox import Sandbox, SandboxError


def payload():
    return dict(format=FORMAT, operation_id=uuid4().hex, job_kind='prepare',
                runtime='runtime', **bundle_profile(),
                config=dict(command=['./check'], cpu_ms=1000, memory_mb=512,
                            output_bytes=1024, wall_seconds=10, output_file='stdout',
                            compile_language=None, export_files=[]),
                files={'.input': {'base64': '', 'executable': False}})


def test_internal_routing_ignores_client_options(owner, problem, monkeypatch):
    monkeypatch.setattr(get_settings(), 'preparation_enabled', True)
    monkeypatch.setattr('app.judge_bridge.capabilities', lambda *_: pytest.fail('queried shared slots'))
    assert 'execution_backend' not in JobOptions.model_json_schema()['properties']
    endpoint = f'/api/problems/{problem}/jobs'
    for key, value in [('execution_backend', 'editor'), ('preparation_enabled', False),
                       ('execution_transport', 'local'), ('tool_kind', 'checker')]:
        response = owner.post(endpoint, json=dict(kind='render', version=0, options={key: value}))
        assert response.status_code in (400, 422), response.text
    for options in ({}, {'execution_backend': 'zoj'}):
        response = owner.post(endpoint, json=dict(kind='render', version=0, options=options))
        assert response.status_code == 202, response.text
        assert 'execution_transport' not in response.json()['options']
        assert 'execution_backend' not in response.json()['options']


def test_show_metrics_without_node_metadata():
    record = {'node_name': 'agent-01', 'agent_version': 'a', 'cpu_ms': 3}
    result = {'solutions': [{'judge_runs': [record]}], 'events': [{'node': 'a'}],
              'testsets': {'node_name': []}, 'execution_runs': [record]}
    shown = public_execution(result)
    assert shown['testsets'] == result['testsets']
    assert shown['solutions'][0]['judge_runs'] == shown['execution_runs'] == [{'cpu_ms': 3}]
    assert 'node' not in shown['events'][0]
    assert record['node_name'] == 'agent-01'


def test_tools_only_and_no_implicit_fallback(monkeypatch):
    monkeypatch.setattr(get_settings(), 'preparation_enabled', True)
    monkeypatch.setattr(get_settings(), 'execution_transport', 'agent')
    calls = []
    def request(check, role=None, value=None, revision=None):
        if role is None:
            return '1'*64
        assert revision == '1'*64
        calls.append(role)
        if role == 'validator':
            raise SandboxError('unavailable')
        return {'status': 'ok', 'exit_code': 0, 'output_base64': base64.b64encode(b'1').decode()}
    monkeypatch.setattr(preparation_rpc, 'request', request)
    box = Sandbox(remote_context={'email': 'test@example.com', 'job_kind': 'verify',
                                  'runtime_revision': 'rev', 'tool_batch_protocol': 'editor-tool-batch-v1'})
    try:
        def shared(*a, **kw):
            calls.append('solution')
            return {'status': 'ok', 'exit_code': 0}, {'id': 'task'}
        monkeypatch.setattr(box.agent_transport, '_execute_payload', shared)
        for kind in ('compile', 'checker', 'generator', 'render', 'package-build'):
            assert box.execute(box.new_folder(), ['test'], tool_kind=kind)['output'] == b'1'
        with pytest.raises(SandboxError, match='unavailable'):
            box.execute(box.new_folder(), ['test'], tool_kind='validator')
        box.execute(box.new_folder(), ['test'])
        assert calls == ['compile','checker','generator','render','package-build','validator','solution']
    finally:
        box.close()


def test_admit_only_valid_tool_envelopes():
    assert validate_tool('validator', payload()) == 0
    for role in ['compile', 'render', 'solution', 'interactor', 'judge']:
        with pytest.raises(ValueError):
            validate_tool(role, payload())
    for key, val in [('interactive', True), ('image', 'x'), ('memory_mb', 4096)]:
        request = payload()
        request['config'][key] = val
        with pytest.raises(ValueError):
            validate_tool('checker', request)


def test_single_build_and_content_invalidation():
    cache = BuildCache()
    calls = []
    def build():
        calls.append(1)
        time.sleep(.005)
        return {'status': 'ok', 'exit_code': 0}
    def execute(revision='a', role='compile', command='a'):
        request = payload()
        request['config']['command'] = [command]
        return cache.get(role, request, revision, lambda: None, build)[1]
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(execute, ['a'] * 4)) == 3
    assert not execute('b') and not execute(command='b')
    assert not execute(role='checker') and not execute(role='checker')
    assert len(calls) == 5
    assert not execute(role='package-build') and execute(role='package-build')


def test_failed_compiles_and_large_builds_not_cached():
    cache = BuildCache(100)
    for result in (dict(status='ok', exit_code=1), dict(status='ok', exit_code=0, data='x'*100)):
        for _ in range(2):
            assert not cache.get('compile', payload(), 'rev', lambda: None, lambda: result)[1]


def test_socket_rejects_oversize_before_reading_and_notices_cancel():
    a,b = socket.socketpair()
    with a, b:
        a.sendall(preparation_rpc.FRAME.pack(1000000))
        with pytest.raises(ValueError):
            preparation_rpc.receive(b, 32, lambda: None)
        def cancel():
            raise RuntimeError('cancel')
        with pytest.raises(RuntimeError, match='cancel'):
            preparation_rpc.receive(b, 32, cancel)


def test_skip_empty_stale_and_dedicated_warmups(problem, monkeypatch):
    monkeypatch.setattr(core_judge, 'enabled', lambda: True)
    doc = dict(checker='std::wcmp', files={})
    with SessionLocal() as db:
        prepared_judging.enqueue(db,problem,doc)
        db.commit()
        assert db.get(PreparedWarm,problem)
        for name in ('', 'missing.cpp', None, 'std::missing'):
            prepared_judging.enqueue(db, problem, dict(doc,checker=name))
            db.commit()
            assert not db.get(PreparedWarm,problem)
        monkeypatch.setattr(get_settings(), 'preparation_enabled', True)
        prepared_judging.enqueue(db, problem, doc)
        db.commit()
        assert not db.get(PreparedWarm,problem)
    monkeypatch.setattr(prepared_judging, 'seed', lambda: pytest.fail('global seed'))
    prepared_judging.run(threading.Event(),threading.Event(),threading.Event())


def test_old_imports_keep_explicit_custom_and_modified_files(problem):
    from app.storage import put_blob
    from app.resources import tool_files
    from app.judge_bridge import checker_files
    with SessionLocal() as db:
        files = {}
        for name, body in [('sample-001.in', b'1'), ('sample-001.out', b'2'),
                           ('intake-source.json', json.dumps(dict(format='zoj-editor-intake-v1',
                             normalized_sha256='a'*64,korean_statement=dict(examples=[dict(input='1',output='2')]))).encode())]:
            files[name] = dict(name=name,kind='aux',**put_blob(db,problem,body))
        db.commit()
    doc = dict(checker='std::wcmp',files=files)
    original = copy.deepcopy(doc)
    assert not tool_files(doc)
    assert len(checker_files(doc)[1]) == 2
    assert doc == original
    assert tool_files(dict(doc,checker='mine.cpp')) == files
    assert tool_files(dict(doc,info={'interactive':True})) == files
    files['sample-001.in']['attach_to_build'] = True
    files['sample-001.out']['sha256'] = 'a'*64
    assert set(tool_files(doc)) == {'sample-001.in','sample-001.out'}


@pytest.mark.parametrize("expected", ["TLE", "AC"])
def test_stress_and_reduction_keep_judge_verdict(problem, tmp_path, monkeypatch, expected):
    from types import SimpleNamespace
    from test_judge_bridge import fixture_data
    from app.pipeline import Pipeline
    from app.stress_search import StressSearch
    from app.stress_minimizer import CounterexampleMinimizer
    from app import stress_judging, reference_generation

    monkeypatch.setattr(get_settings(), 'preparation_enabled', True)
    p = fixture_data(problem, tmp_path)
    p.job.kind = 'stress'
    p.remote_judging = p.native_reference = True
    p.sandbox.agent_transport = object()
    p.run_solution = Pipeline.run_solution.__get__(p)
    p.checker = p.program = lambda *a: pytest.fail('local solution or repeated verdict')
    p.result_lock = threading.RLock()
    p.stress_judge_budget = threading.BoundedSemaphore(1)
    p.blob = lambda content: 'd'*64
    calls = []
    def reference(*args):
        calls.append('reference')
        return 'AC', {'output': b'3\n', 'cpu_ms': 1}
    def batch(pipeline, identity, name, *args):
        calls.append(name)
        return dict(id='judge1',node_name='judge',agent_version='1',runtime_revision='test',
                    status='done',cases=[dict(verdict='AC' if name=='main.cpp' else expected,
                    cpu_ms=1005,wall_ms=1300,memory_kb=32,comment='')])
    monkeypatch.setattr(reference_generation,'run',reference)
    monkeypatch.setattr(stress_judging,'run_batch',batch)
    verdict, ref = p.run_solution('main.cpp',b'1 2\n')
    assert verdict=='AC' and ref['cpu_ms']==1005
    for run in (StressSearch.compare, CounterexampleMinimizer.verdict):
        verdict, actual, _ = run(SimpleNamespace(p=p),'candidate.cpp',b'1 2\n',ref['output'])
        assert verdict==expected and actual['cpu_ms']==1005 and actual['judged_by_zoj']
    assert calls == ['reference','main.cpp','candidate.cpp','candidate.cpp']
    p.remote_judging=False
    with pytest.raises(SandboxError):
        p.run_solution('candidate.cpp',b'1 2\n',ref['output'])


def test_reserve_before_upload_accounts_for_compiler_and_input():
    small = payload()
    big = copy.deepcopy(small)
    big['files']['.input']['base64'] = base64.b64encode(b'0'*4096).decode()
    assert preparation_rpc.reservation(big) > preparation_rpc.reservation(small)
    big['config']['memory_mb'] = 2048
    assert preparation_rpc.reservation(big) > 2048 * 1024**2
