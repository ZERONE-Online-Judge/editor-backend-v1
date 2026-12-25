import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import reference_generation as reference
from app.agent_sandbox import AgentSandbox, require_agent_job
from app.pipeline import Pipeline
from app.sandbox import SandboxError
from test_judge_bridge import fixture_data
from app.db import SessionLocal
from app.storage import put_blob


def test_online_execution_never_falls_back_to_editor_local_runtime(monkeypatch):
    for kind in ['prepare','verify','stress','package','render','validator-tests','checker-tests']:
        with pytest.raises(HTTPException):
            require_agent_job(SimpleNamespace(kind=kind, options={'execution_transport':'local','execution_backend':'editor'}))
    with pytest.raises(SandboxError):
        AgentSandbox()
    sandbox = AgentSandbox(remote_context={'email':'test@example.com','job_kind':'prepare','runtime_revision':'v1'})
    try:
        assert sandbox.agent_transport is not None
        sandbox.agent_transport = None
        monkeypatch.setattr('app.sandbox.subprocess.Popen', lambda *_a, **_k: pytest.fail('Local processes must never start'))
        with pytest.raises(SandboxError):
            sandbox._execute(None, None)
    finally:
        sandbox.close()


@pytest.mark.parametrize('verdict,truncated,missing', [('AC',False,False),('TLE',False,False),('AC',True,False),('AC',False,True)])
def test_reference_requires_full_output_and_preserves_native_verdict(problem,tmp_path,monkeypatch,verdict,truncated,missing):
    p = fixture_data(problem,tmp_path)
    p.actor_account_id = '0915bde0-302b-4a47-b8f5-b9aa3c2eee38'
    p.blob = lambda content: save(p.job.problem_id, content)
    sha = p.blob(b'3\n')
    p.stress_judge_budget = threading.BoundedSemaphore(1)
    p.result_lock = threading.RLock()
    p.publish = lambda _: None
    def batch(proxy,identity,name,set_name,tests,attempt,cancel):
        assert proxy.reference_output and proxy.doc is p.doc and proxy.job is p.job
        assert proxy.actor_account_id == p.actor_account_id
        assert tests[0]['input_sha'] == p.blob(b'1 2\n')
        return {'id':'run','status':'accepted' if verdict=='AC' else 'time_limit_exceeded',
                'node_name':'agent1','cases':[{'verdict':verdict,'actual_sha':None if missing else sha,
                'output_truncated':truncated,'cpu_ms':123,'memory_kb':234,'wall_ms':None,'comment':''}]}
    monkeypatch.setattr(reference,'run_batch',batch)
    if truncated or missing:
        with pytest.raises(SandboxError): reference.run(p,'main.cpp',b'1 2\n')
    else:
        status,result=reference.run(p,'main.cpp',b'1 2\n')
        assert status==verdict and result['cpu_ms']==123 and result['output']==b'3\n'
        assert p.result['execution_runs'][-1]['runtime']=='reference'
    assert p.stress_judge_budget.acquire(blocking=False)


def save(problem,content):
    with SessionLocal() as db:
        sha=put_blob(db,problem,content)['sha256']
        db.commit()
        return sha


def test_pipeline_main_generation_cannot_use_preparation_runner(monkeypatch):
    p=SimpleNamespace(native_reference=True, doc={"info":{"interactive":False}})
    monkeypatch.setattr(reference,'run',lambda *args: ('AC',{'native':True}))
    assert Pipeline.run_solution(p,'main.py',b'1',preparation=True)==('AC',{'native':True})


def reference_pipeline(problem,tmp_path):
    p=fixture_data(problem,tmp_path)
    p.blob=lambda content:save(problem,content)
    p.stress_judge_budget=threading.BoundedSemaphore(1)
    p.result_lock=threading.RLock()
    p.publish=lambda _:None
    p.reference_coalescer=reference.coalescer(p)
    return p


def reference_record(p,tests,*,truncated=False):
    return {'id':'run','status':'accepted','cases':[{'index':test['index'],'verdict':'AC',
        'actual_sha':test['input_sha'],'output_truncated':truncated and test==tests[-1],
        'cpu_ms':20,'memory_kb':100,'wall_ms':22,'comment':''} for test in tests]}


def test_independent_reference_calls_share_native_assignment_and_restore_distinct_outputs(problem,tmp_path,monkeypatch):
    from app.parallel import ordered_work
    p=reference_pipeline(problem,tmp_path)
    calls=[]
    def batch(proxy,identity,name,set_name,tests,attempt,cancel):
        assert proxy.reference_output and proxy.reference_output_batch
        calls.append(list(tests))
        return reference_record(p,tests)
    monkeypatch.setattr(reference,'run_batch',batch)
    with ordered_work(lambda value:reference.run(p,'main.cpp',str(value).encode()),range(4),4) as results:
        assert [value[1]['output'] for value in results]==[b'0',b'1',b'2',b'3']
    assert len(calls)==1 and [test['index'] for test in calls[0]]==[1,2,3,4]
    assert len(p.result['execution_runs'])==4
    assert {value['batch_size'] for value in p.result['execution_runs']}=={4}


def test_reference_native_capacity_splits_only_stable_code_and_singletons_keep_old_path(problem,tmp_path,monkeypatch):
    from app.parallel import ordered_work
    p=reference_pipeline(problem,tmp_path)
    calls=[]
    def batch(proxy,identity,name,set_name,tests,attempt,cancel):
        calls.append((len(tests),proxy.reference_output_batch))
        if proxy.reference_output_batch:
            return {'id':'capacity','status':'system_error','judge_message':'reference_batch_capacity_unavailable','cases':[]}
        return reference_record(p,tests)
    monkeypatch.setattr(reference,'run_batch',batch)
    with ordered_work(lambda value:reference.run(p,'main.cpp',str(value).encode()),range(4),4) as results:
        assert [value[1]['output'] for value in results]==[b'0',b'1',b'2',b'3']
    assert calls==[(4,True),(2,True),(1,False),(1,False),(2,True),(1,False),(1,False)]


@pytest.mark.parametrize('failure',['truncated','missing','other_system_error'])
def test_reference_batch_failure_never_publishes_partial_children(problem,tmp_path,monkeypatch,failure):
    from app.parallel import ordered_work
    p=reference_pipeline(problem,tmp_path)
    calls=[]
    def batch(proxy,identity,name,set_name,tests,attempt,cancel):
        calls.append(len(tests))
        value=reference_record(p,tests,truncated=failure=='truncated')
        if failure=='missing':value['cases'].pop()
        if failure=='other_system_error':value.update(status='system_error',judge_message='other_failure',cases=[])
        return value
    monkeypatch.setattr(reference,'run_batch',batch)
    with pytest.raises(SandboxError):
        with ordered_work(lambda value:reference.run(p,'main.cpp',str(value).encode()),range(4),4) as results:list(results)
    assert calls==[4]
    assert p.result.get('execution_runs',[])==[]


def test_reference_unknown_owner_preserves_private_intent_and_archive(problem,tmp_path,monkeypatch):
    from app import judge_bridge,core_judge
    p=fixture_data(problem,tmp_path)
    p.reference_output=True
    p.reference_output_batch=True
    p.reference_batch_owner=True
    monkeypatch.setattr(core_judge,'enabled',lambda:True)
    monkeypatch.setattr(core_judge,'snapshot_submit',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('lost owner acknowledgement')))
    monkeypatch.setattr(core_judge,'cancel',lambda owner:{'id':owner,'status':'waiting'})
    with pytest.raises(RuntimeError,match='lost owner'):
        judge_bridge.run_batch(p,object(),'main.cpp','tests',p.result['testsets']['tests'],0,threading.Event())
    assert len(list(tmp_path.glob('*.judge.zip')))==len(list(tmp_path.glob('*.judge.intent')))==1


def test_reference_byte_capacity_splits_before_blob_zip_or_result_copies(problem,tmp_path,monkeypatch):
    from app.parallel import ordered_work
    from app import parallel
    p=reference_pipeline(problem,tmp_path)
    monkeypatch.setattr(parallel,'MEMORY_BUDGET_BYTES',1000)
    monkeypatch.setattr(parallel,'memory_required',lambda inputs,outputs:outputs//(128*1024**2)*600)
    original=p.blob
    def blob(content):
        assert parallel.transfer_budget.used==600
        return original(content)
    p.blob=blob
    calls=[]
    def batch(proxy,identity,name,set_name,tests,attempt,cancel):
        calls.append((len(tests),proxy.reference_output_batch))
        return reference_record(p,tests)
    monkeypatch.setattr(reference,'run_batch',batch)
    with ordered_work(lambda value:reference.run(p,'main.cpp',str(value).encode()),range(4),4) as results:
        assert [value[1]['output'] for value in results]==[b'0',b'1',b'2',b'3']
    assert calls==[(1,False)]*4
    assert parallel.transfer_budget.used==0
