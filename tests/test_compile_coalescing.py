from concurrent.futures import ThreadPoolExecutor
import threading
from types import SimpleNamespace

import pytest
from app.db import SessionLocal
from app.pipeline import Pipeline
from app.sandbox import SandboxError
from app.storage import put_blob
from test_tool_batch_transport import setup


def pipeline(problem,sandbox):
    def source(name):
        with SessionLocal() as db:
            sha=put_blob(db,problem,b'int main(){return 0;}')['sha256'];db.commit()
        return {'name':name,'sha256':sha,'language':'cpp17','kind':'source'}
    p=Pipeline.__new__(Pipeline)
    p.program_lock=threading.RLock();p.program_locks={};p.programs={}
    p.doc={'files':{name:source(name) for name in ['a.cpp','b.cpp']},'solutions':{}}
    p.sandbox=sandbox;p.event=lambda *args,**kwargs:None
    return p


def success(folder):
    (folder/'run').mkdir(exist_ok=True)
    return {'status':'ok','exit_code':0,'stderr':'','output':b''}


def test_independent_sources_overlap_through_both_pipeline_and_compile_cache_locks(problem,setup,monkeypatch):
    sandbox,_=setup;p=pipeline(problem,sandbox)
    rendezvous=threading.Barrier(2,timeout=5)
    calls=[];lock=threading.Lock()
    def compile(folder,*args,**kwargs):
        with lock:calls.append(folder)
        rendezvous.wait()
        return success(folder)
    monkeypatch.setattr(sandbox,'execute',compile)
    with ThreadPoolExecutor(max_workers=2) as pool:
        values=[pool.submit(p.program,name) for name in ['a.cpp','b.cpp']]
        assert [value.result(timeout=6).name for value in values]==['a.cpp','b.cpp']
    assert len(calls)==len(p.programs)==len(sandbox.programs)==2
    assert all(len(key)==7 for key in sandbox.programs)  # full policy/resource cache key remains intact


def test_same_key_compiles_once_and_every_waiter_reuses_the_complete_program(problem,setup,monkeypatch):
    sandbox,_=setup;p=pipeline(problem,sandbox)
    entered=threading.Event();release=threading.Event();calls=[]
    def compile(folder,*args,**kwargs):
        calls.append(folder);entered.set();assert release.wait(5)
        return success(folder)
    monkeypatch.setattr(sandbox,'execute',compile)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures=[pool.submit(p.program,'a.cpp') for _ in range(8)]
        assert entered.wait(5)
        release.set()
        values=[future.result(timeout=5) for future in futures]
    assert len(calls)==1 and all(value is values[0] for value in values)


def test_failed_compile_is_not_cached_and_can_retry_same_key(problem,setup,monkeypatch):
    sandbox,_=setup;p=pipeline(problem,sandbox);calls=[]
    def compile(folder,*args,**kwargs):
        calls.append(folder)
        if len(calls)==1:return {'status':'ok','exit_code':1,'stderr':'bad compile','output':b''}
        return success(folder)
    monkeypatch.setattr(sandbox,'execute',compile)
    with pytest.raises(SandboxError,match='bad compile'):p.program('a.cpp')
    assert not p.programs and not sandbox.programs
    program=p.program('a.cpp')
    assert p.program('a.cpp') is program and len(calls)==2


@pytest.mark.parametrize('layer',['pipeline','sandbox'])
def test_same_key_lock_wait_is_cancellable_and_retry_releases_lock(problem,setup,monkeypatch,layer):
    sandbox,_=setup;p=pipeline(problem,sandbox)
    source=p.doc['files']['a.cpp'];cancelled=threading.Event();waiting=threading.Event()
    def check():
        waiting.set()
        if cancelled.is_set():raise RuntimeError('cancelled key waiter')
    monkeypatch.setattr(sandbox,'check_cancelled',check)
    monkeypatch.setattr(sandbox,'execute',lambda folder,*a,**k:success(folder))
    key=('a.cpp',False) if layer=='pipeline' else ('a.cpp',source['sha256'],False)
    locks=p.program_locks if layer=='pipeline' else sandbox.compile_locks
    locks[key]=threading.RLock()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with locks[key]:
            future=pool.submit(p.program,'a.cpp') if layer=='pipeline' else pool.submit(sandbox.compile,source,[])
            assert waiting.wait(2)
            cancelled.set()
            with pytest.raises(RuntimeError,match='key waiter'):future.result(timeout=2)
        cancelled.clear()
        program=pool.submit(p.program,'a.cpp').result(timeout=5)
    assert program.name=='a.cpp'


def test_per_key_locks_remain_reentrant_and_policy_cache_keys_remain_distinct(problem,setup,monkeypatch):
    sandbox,_=setup;p=pipeline(problem,sandbox);source=p.doc['files']['a.cpp'];calls=[]
    def compile(folder,*args,**kwargs):
        calls.append(folder)
        return success(folder)
    monkeypatch.setattr(sandbox,'execute',compile)
    p.program_locks[('a.cpp',False)]=threading.RLock()
    sandbox.compile_locks[('a.cpp',source['sha256'],False)]=threading.RLock()
    with p.program_locks[('a.cpp',False)], sandbox.compile_locks[('a.cpp',source['sha256'],False)]:
        first=p.program('a.cpp')
    changed=dict(source,entry_class='DifferentPolicy')
    second=sandbox.compile(changed,list(p.doc['files'].values()))
    assert first is not second and len(calls)==2
    assert len(sandbox.programs)==2 and len(sandbox.compile_locks)==1
