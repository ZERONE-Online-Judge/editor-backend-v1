"""Authoring lifecycle contracts independent of installed Docker toolchains."""
import hashlib
from pathlib import Path

import pytest

from app import sandbox
from app.judge_catalog import CATALOG_DIGEST, PROFILES, runtime_profile_id


def test_program_cache_is_scoped_to_profile_entrypoint_and_resource_bytes(monkeypatch):
    blobs={}
    def source(name,code,language='cpp17',kind='source',**extra):
        sha=hashlib.sha256(code.encode()).hexdigest();blobs[sha]=code.encode()
        return {'name':name,'sha256':sha,'language':language,'kind':kind,**extra}
    monkeypatch.setattr(sandbox,'read_blob',lambda sha:blobs[sha])
    calls=[]
    def execute(self,folder,command,**kwargs):
        calls.append(kwargs)
        (folder/'run').mkdir()
        (folder/'run/program').write_bytes(b'opaque compiled artifact')
        return {'status':'ok','exit_code':0,'stderr':'','output':b''}
    monkeypatch.setattr(sandbox.Sandbox,'execute',execute)
    engine=sandbox.Sandbox()
    try:
        main=source('Main.cc','int main(){return answer();}')
        first=source('grader.cc','int answer(){return 1;}',compile_with_solution=True)
        second=source('grader.cc','int answer(){return 2;}',compile_with_solution=True)
        a=engine.compile(main,[first],is_solution=True)
        assert engine.compile(main,[first],is_solution=True) is a
        b=engine.compile(main,[second],is_solution=True)
        assert b is not a and len(calls)==2
        assert b.runtime_profile_id==runtime_profile_id('cpp17')
        assert all(c['language_profile_id']==runtime_profile_id('cpp17') for c in calls)
    finally:
        engine.close()


@pytest.mark.parametrize('language', list(PROFILES))
def test_each_active_authoring_language_compiles_with_its_exact_profile(monkeypatch, language):
    profile=PROFILES[language]
    code=b'public class Main{}' if profile['artifact']=='classes' else b'synthetic source'
    monkeypatch.setattr(sandbox,'read_blob',lambda _:code)
    calls=[]
    def execute(self,folder,command,**kwargs):
        calls.append((command,kwargs))
        (folder/'run').mkdir()
        return {'status':'ok','exit_code':0,'stderr':'','output':b''}
    monkeypatch.setattr(sandbox.Sandbox,'execute',execute)
    engine=sandbox.Sandbox()
    try:
        value=engine.compile({'name':profile['sourceName'],'sha256':'a'*64,'kind':'source','language':language},[])
        assert value.language==language and value.runtime_profile_id==profile['profile_id']
        if language=='javascript':
            assert calls==[]
        else:
            command,config=calls[0]
            assert command[0]==profile['compile'][0]
            assert config['compile_language']==language
            assert config['language_profile_id']==profile['profile_id']
            assert config['cpu_ms']==120000
            assert config['environment']['TMPDIR']=='/work/run'
    finally:
        engine.close()


def test_cached_unversioned_program_cannot_run(monkeypatch,tmp_path):
    engine=sandbox.Sandbox()
    monkeypatch.setattr(engine,'execute',lambda *a,**kw:pytest.fail('unversioned program ran'))
    try:
        value=sandbox.Program('Main.cc','cpp17',tmp_path,['./program'])
        with pytest.raises(sandbox.SandboxError,match='runtime_profile_mismatch'):
            engine.run(value)
    finally:
        engine.close()


def test_program_cannot_reuse_same_named_profile_from_another_catalog(monkeypatch,tmp_path):
    engine=sandbox.Sandbox()
    monkeypatch.setattr(engine,'execute',lambda *a,**kw:pytest.fail('wrong catalog ran'))
    try:
        value=sandbox.Program('Main.cc','cpp17',tmp_path,['./program'],runtime_profile_id('cpp17'),'0'*64)
        with pytest.raises(sandbox.SandboxError,match='runtime_profile_mismatch'):
            engine.run(value)
    finally:
        engine.close()


@pytest.mark.parametrize(("language","expected"), [("csharp","nofile=1024:1024"),("cpp17","nofile=256:256"),(None,"nofile=256:256")])
def test_only_csharp_compile_raises_the_local_container_descriptor_cap(monkeypatch,tmp_path,language,expected):
    from types import SimpleNamespace
    calls=[]
    def capture(args,**kwargs):
        calls.append(args)
        raise RuntimeError("captured isolated launch")
    monkeypatch.setattr(sandbox.subprocess,"Popen",capture)
    monkeypatch.setattr(sandbox.subprocess,"run",lambda *args,**kwargs:SimpleNamespace(returncode=0,stdout="",stderr=""))
    monkeypatch.setattr(sandbox.get_settings(),"work_dir",tmp_path/"owned-work")
    class FixedTaskFS:
        def __init__(self,folder,name,labels,**kw):self.labels=labels
        def open(self,check):check()
        def runtime_mounts(self):return []
        def close(self):pass
    monkeypatch.setattr(sandbox,"DockerTaskFilesystem",FixedTaskFS)
    instance=sandbox.Sandbox()
    instance.resolve_image=lambda label:"sha256:"+"a"*64
    instance.taskfs_metadata=lambda:{"taskfs_helper_image_id":"sha256:"+"b"*64}
    try:
        with pytest.raises(RuntimeError,match="captured isolated launch"):
            instance._execute(instance.new_folder(),["synthetic"],compile_language=language)
    finally:
        instance.close()
    assert expected in calls[0]
    assert "--network=none" in calls[0] and "--read-only" in calls[0] and "--pids-limit=128" in calls[0]


def test_old_sdk_with_same_catalog_cannot_bypass_finite_workspace_policy(monkeypatch):
    from types import SimpleNamespace
    from app.judge_catalog import CATALOG_ID
    def inspect(args,**kw):
        query=args[-1]
        value=CATALOG_ID if 'zoj.catalog_id' in query else CATALOG_DIGEST if 'zoj.catalog_digest' in query else '' if 'zoj.taskfs.supervisor' in query else 'sha256:'+'a'*64
        return SimpleNamespace(returncode=0,stdout=value)
    monkeypatch.setattr(sandbox.subprocess,'run',inspect)
    engine=sandbox.Sandbox()
    try:
        with pytest.raises(sandbox.SandboxError,match='runtime_catalog_mismatch'):engine.resolve_image('old-runtime')
    finally:engine.close()
