"""Expose only structured trusted helper failures, never actor/Docker output."""
import json
from types import SimpleNamespace
import pytest
from app import taskfs_docker as client


def failure(stderr):
    return SimpleNamespace(returncode=70, stdout='untrusted stdout /private/project', stderr=stderr)


def test_helper_close_preserves_bounded_trusted_lower_causes(monkeypatch):
    detail={'taskfs_error':'infrastructure','type':'TaskFSCleanupError','causes':[
        {'type':'TaskFSCleanupError','errno':None,'message':'Exact taskFS cleanup could not be confirmed'},
        {'type':'TaskFSUUIDMismatch','errno':None,'message':'Active taskFS filesystem UUID changed'}]}
    monkeypatch.setattr(client.subprocess,'run',lambda *a,**k:failure(json.dumps(detail)))
    with pytest.raises(client.DockerTaskFSError,match='Active taskFS filesystem UUID changed') as caught:
        client.docker('exec','owned-helper','python','-m','app.taskfs','close',helper_error=True)
    assert caught.value.helper_error==detail
    assert '/private' not in str(caught.value)


def test_normal_docker_failures_never_echo_stderr(monkeypatch):
    monkeypatch.setattr(client.subprocess,'run',lambda *a,**k:failure('synthetic private-marker'))
    with pytest.raises(client.DockerTaskFSError) as caught:client.docker('exec','actor','program')
    assert 'private-marker' not in str(caught.value)


@pytest.mark.parametrize('detail',[
    {'taskfs_error':'infrastructure','type':'Untrusted','causes':[]},
    {'taskfs_error':'infrastructure','type':'TaskFSError','causes':[{'type':'TaskFSError','message':'/private/secret'}]},
    {'taskfs_error':'infrastructure','type':'TaskFSError','causes':[{'type':'TaskFSError','message':'token '+ 'a'*32}]},
    {'taskfs_error':'infrastructure','type':'TaskFSError','causes':[{'type':'OSError','message':'user-data'}]},
    {'taskfs_error':'infrastructure','type':'TaskFSError','causes':[{'type':'TaskFSCommandError','tool':'/private/secret','returncode':2}]},
    {'taskfs_error':'infrastructure','type':'TaskFSError','causes':[{'type':'TaskFSError'}]*7},
    {'taskfs_error':'infrastructure','type':'TaskFSError','causes':[],'source':'user-code'},
])
def test_invalid_helper_diagnostic_is_not_echoed(monkeypatch,detail):
    monkeypatch.setattr(client.subprocess,'run',lambda *a,**k:failure(json.dumps(detail)))
    with pytest.raises(client.DockerTaskFSError) as caught:
        client.docker('exec','owned-helper','close',helper_error=True)
    assert getattr(caught.value,'helper_error',None) is None
    assert 'private' not in str(caught.value) and 'user-data' not in str(caught.value)


def test_helper_diagnostic_adds_no_new_retry_or_subprocess(monkeypatch):
    calls=[]
    def run(*args,**kw):calls.append((args,kw));return failure('not structured')
    monkeypatch.setattr(client.subprocess,'run',run)
    with pytest.raises(client.DockerTaskFSError):client.docker('exec','helper','close',timeout=7,helper_error=True)
    assert len(calls)==1 and calls[0][1]['timeout']==7
