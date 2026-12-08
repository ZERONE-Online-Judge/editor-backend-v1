import base64
import io
import json
import threading
import zipfile
from types import SimpleNamespace

import pytest
from app import agent_transport, core_judge
from app.execution_protocol import BATCH_PROTOCOL, BATCH_RESULT_FORMAT, PROTOCOL
from app.parallel import ordered_work
from app.sandbox import Sandbox
from app.config import get_settings


def result(body=b'x'):
    return {'status':'ok','exit_code':0,'cpu_ms':1,'wall_ms':2,'memory_kb':3,'stderr':'',
            'output_base64':base64.b64encode(body).decode(),'artifacts':{}}


@pytest.fixture
def setup(monkeypatch):
    calls = []
    monkeypatch.setattr(get_settings(), 'execution_transport', 'agent')
    monkeypatch.setattr(core_judge, 'enabled', lambda: True)
    def submit(path, digest, operation_id, runtime, kind, **kwargs):
        with zipfile.ZipFile(path) as archive:
            manifest=json.loads(archive.read('manifest.json'))
            def output(payload):
                return result(archive.read('blobs/'+payload['files']['.input']['sha256']))
            task_type=kwargs.get('task_type', PROTOCOL)
            calls.append((task_type,manifest))
            if task_type == BATCH_PROTOCOL:
                value={'format':BATCH_RESULT_FORMAT,'operation_id':operation_id,'items':[
                    {'operation_id':entry['payload']['operation_id'],'tool_kind':entry['tool_kind'],
                     'result':output(entry['payload'])} for entry in manifest['items']]}
            else:value=output(manifest)
        return {'id':operation_id,'status':'completed','result':value}
    monkeypatch.setattr(core_judge, 'task_submit', submit)
    monkeypatch.setattr(core_judge, 'cancel', lambda task_id: {'id':task_id,'status':'cancelled'})
    monkeypatch.setattr('app.sandbox.subprocess.run', lambda *a,**k: pytest.fail('Local Docker must not run'))
    sandbox=Sandbox(remote_context={'email':'author@example.com','job_kind':'prepare','runtime_revision':'test',
                                    'tool_batch_protocol':BATCH_PROTOCOL})
    yield sandbox,calls
    sandbox.close()


def execute(sandbox, value, output_bytes=1024):
    folder=sandbox.new_folder()
    return sandbox.execute(folder,['trusted-generator'],str(value).encode(),output_bytes=output_bytes,
                           tool_kind='generator')['output']


def test_independent_ordered_work_forms_one_slot_batch_and_keeps_input_order(setup):
    sandbox,calls=setup
    with ordered_work(lambda value: execute(sandbox,value), range(4), 4, sandbox.check_cancelled) as results:
        assert list(results)==[b'0',b'1',b'2',b'3']
    assert len(calls)==1 and calls[0][0]==BATCH_PROTOCOL
    assert len(calls[0][1]['items'])==4
    assert len(sandbox.agent_transport.records)==4
    assert len({row['task_id'] for row in sandbox.agent_transport.records})==1
    assert not list(sandbox.root.glob('*.task.*'))


def test_large_output_budget_splits_without_lowering_child_limits(setup):
    sandbox,calls=setup
    with ordered_work(lambda value: execute(sandbox,value,128*1024**2), range(4), 4) as results:
        assert list(results)==[b'0',b'1',b'2',b'3']
    assert [len(value['items']) for _,value in calls]==[3,1]
    assert all(entry['payload']['config']['output_bytes']==128*1024**2 for _,value in calls for entry in value['items'])


@pytest.mark.parametrize('cap',['tool_batch_max_wire_bytes','tool_batch_max_result_bytes'])
def test_core_custom_caps_fall_back_to_unchanged_single(setup, cap):
    sandbox,calls=setup
    sandbox.agent_transport.context[cap]=1
    with ordered_work(lambda value: execute(sandbox,value), range(4), 4) as results:
        assert list(results)==[b'0',b'1',b'2',b'3']
    assert [kind for kind,_ in calls]==[PROTOCOL]*4
    assert all(value['config']['output_bytes']==1024 for _,value in calls)


def test_capability_absent_and_untrusted_solution_do_not_coalesce(setup):
    sandbox,calls=setup
    sandbox.agent_transport.context.pop('tool_batch_protocol')
    assert execute(sandbox,1)==b'1'
    sandbox.agent_transport.context['tool_batch_protocol']=BATCH_PROTOCOL
    folder=sandbox.new_folder()
    assert sandbox.execute(folder,['solution'],b'solution')['output']==b'solution'
    assert [kind for kind,_ in calls]==[PROTOCOL,PROTOCOL]


def test_incomplete_batch_fails_all_children_and_cancels_one_owner(setup, monkeypatch):
    sandbox,calls=setup
    original=core_judge.task_submit
    cancelled=[]
    def bad(*args,**kwargs):
        task=original(*args,**kwargs)
        task['result']['items'].pop()
        return task
    monkeypatch.setattr(core_judge,'task_submit',bad)
    monkeypatch.setattr(core_judge,'cancel',lambda owner: cancelled.append(owner) or {'id':owner,'status':'cancelled'})
    folders=[]
    def child(value):
        folder=sandbox.new_folder();folders.append(folder)
        return sandbox.execute(folder,['generator'],str(value).encode(),tool_kind='generator')
    with pytest.raises(ValueError):
        with ordered_work(child, range(4), 4) as results:list(results)
    assert len(calls)==len(cancelled)==1
    assert all(not (folder/'.output').exists() for folder in folders)
    assert sandbox.agent_transport.records==[]


def test_cancel_unknown_keeps_owner_archive_and_intent(setup, monkeypatch):
    sandbox,calls=setup
    monkeypatch.setattr(core_judge,'task_submit',lambda *args,**kwargs: (_ for _ in ()).throw(RuntimeError('lost ack')))
    monkeypatch.setattr(core_judge,'cancel',lambda owner: {'id':owner,'status':'waiting'})
    with pytest.raises(RuntimeError,match='lost ack'): execute(sandbox,1)
    assert len(list(sandbox.root.glob('*.task.zip')))==1
    assert len(list(sandbox.root.glob('*.task.intent')))==1
    from app.workspace_cleanup import cleanup_external
    assert cleanup_external(sandbox.root) is False
    monkeypatch.setattr(core_judge,'cancel',lambda owner:{'id':owner,'status':'cancelled'})


def test_cancel_in_flight_batch_drains_one_owner_before_all_children_raise(setup,monkeypatch):
    sandbox,calls=setup
    revoked=threading.Event()
    cancelled=[]
    def check():
        if revoked.is_set():raise RuntimeError('cancelled')
    sandbox.check_cancelled=check
    sandbox.agent_transport.coalescer.check=check
    def submit(path,digest,operation_id,*args,**kwargs):
        calls.append(operation_id)
        revoked.set()
        return {'id':operation_id,'status':'waiting'}
    monkeypatch.setattr(core_judge,'task_submit',submit)
    monkeypatch.setattr(core_judge,'cancel',lambda owner:cancelled.append(owner) or {'id':owner,'status':'cancelled'})
    with pytest.raises(RuntimeError,match='cancelled'):
        with ordered_work(lambda value:execute(sandbox,value),range(4),4) as results:list(results)
    assert len(calls)==len(cancelled)==1
    assert not list(sandbox.root.glob('*.task.*'))
    assert sandbox.agent_transport.records==[]


def test_twelve_ordered_callers_dispatch_three_four_child_cohorts_concurrently(setup,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    sandbox,calls=setup
    monkeypatch.setattr(get_settings(),'execution_concurrency',12)
    original=core_judge.task_submit
    rendezvous=threading.Barrier(3,timeout=5)
    lock=threading.Lock()
    active=0
    maximum=0
    def submit(*args,**kwargs):
        nonlocal active,maximum
        with lock:
            active+=1
            maximum=max(maximum,active)
        try:
            rendezvous.wait()
            return original(*args,**kwargs)
        finally:
            with lock:active-=1
    monkeypatch.setattr(core_judge,'task_submit',submit)
    with ordered_work(lambda value:execute(sandbox,value),range(12),12) as results:
        assert list(results)==[str(value).encode() for value in range(12)]
    assert len(calls)==3 and [len(value['items']) for _,value in calls]==[4,4,4]
    assert maximum==3


def test_coalescer_never_runs_more_than_three_cohorts():
    from concurrent.futures import ThreadPoolExecutor
    from app.tool_coalescing import ToolCoalescer
    lock=threading.Lock();release=threading.Event();entered=threading.Event()
    active=0;maximum=0;calls=0
    def execute(items,check):
        nonlocal active,maximum,calls
        with lock:
            active+=1;calls+=1;maximum=max(maximum,active)
            if active==3:entered.set()
        assert release.wait(5)
        check()
        with lock:active-=1
        return items
    collector=ToolCoalescer(execute,lambda:None,key=lambda value:'same')
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures=[pool.submit(collector.submit,value) for value in range(16)]
        assert entered.wait(5)
        with lock:assert active==calls==3
        release.set()
        assert [future.result(timeout=5) for future in futures]==list(range(16))
    assert maximum==3 and calls==4
