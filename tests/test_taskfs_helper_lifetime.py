"""Deterministic close-exec/PID1 lifetime interleavings; no Docker required."""
import json
import signal
from threading import Event, Thread

import pytest

from app import taskfs, taskfs_helper


def signals():
    handlers = {}
    original = object()
    restored = []
    def install(number, handler):
        assert number == signal.SIGTERM
        if handler is original:
            restored.append(True)
        else:
            handlers[number] = handler
        return original
    return handlers, restored, install


def test_canonical_return_after_rmdir_cannot_kill_close_exec_before_ack():
    """The old primary process ends here; the wrapper must remain alive."""
    handlers, restored, install = signals()
    folder_deleted, owner_idle, close_can_ack, close_ack, stop_requested = [Event() for _ in range(5)]
    events, errors = [], []
    def canonical_serve():
        assert folder_deleted.wait(2)
        events.append('canonical-lease-released')
        # canonical serve returns before the concurrently running exec's ACK.
    def sleep(seconds):
        assert seconds == .05
        owner_idle.set()
        assert stop_requested.wait(2)
    def primary():
        try:
            taskfs_helper.serve(canonical_serve, sleep, install)
            events.append('primary-exit')
        except BaseException as error: errors.append(error)
    def close_exec():
        folder_deleted.set()
        assert close_can_ack.wait(2)
        events.append('canonical-close-json-ack')
        close_ack.set()
    owner = Thread(target=primary)
    closer = Thread(target=close_exec)
    owner.start(); closer.start()
    try:
        assert owner_idle.wait(2)
        assert owner.is_alive() and not close_ack.is_set()
        assert events == ['canonical-lease-released']
        close_can_ack.set()
        assert close_ack.wait(2)
        # The real controller sends TERM only after parsing exact token ACK.
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        stop_requested.set()
    finally:
        close_can_ack.set(); stop_requested.set()
        if signal.SIGTERM in handlers: handlers[signal.SIGTERM](signal.SIGTERM, None)
        owner.join(2); closer.join(2)
    assert not owner.is_alive() and not closer.is_alive() and errors == []
    assert events == ['canonical-lease-released', 'canonical-close-json-ack', 'primary-exit']
    assert restored == [True]


def test_term_after_close_ack_waits_for_original_canonical_lease_release():
    handlers, restored, install = signals()
    inside, canonical_can_return = Event(), Event()
    events, errors = [], []
    def canonical_serve():
        inside.set()
        assert canonical_can_return.wait(2)
        events.append('canonical-release')
    def primary():
        try:
            taskfs_helper.serve(canonical_serve, lambda seconds: pytest.fail('TERM already requested'), install)
            events.append('exit')
        except BaseException as error: errors.append(error)
    owner = Thread(target=primary)
    owner.start()
    try:
        assert inside.wait(2)
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert owner.is_alive() and events == []
    finally:
        canonical_can_return.set(); owner.join(2)
    assert not owner.is_alive() and events == ['canonical-release', 'exit'] and errors == []
    assert restored == [True]


def test_canonical_failure_never_becomes_a_ready_idle_helper():
    _, restored, install = signals()
    error = taskfs.TaskFSCleanupError('Exact taskFS cleanup could not be confirmed')
    def fail(): raise error
    with pytest.raises(taskfs.TaskFSCleanupError) as caught:
        taskfs_helper.serve(fail, lambda seconds: pytest.fail('failed canonical serve must not wait'), install)
    assert caught.value is error and restored == [True]


@pytest.mark.parametrize('error,code,kind', [(taskfs.TaskFSCapacityError('capacity'), 75, 'capacity'),
    (taskfs.TaskFSIdentityError('Unsafe taskFS metadata'), 70, 'infrastructure')])
def test_wrapper_preserves_original_structured_infrastructure_failures(monkeypatch, capsys, error, code, kind):
    monkeypatch.setattr(taskfs_helper.sys, 'argv', ['taskfs_helper.py', 'serve'])
    def fail(): raise error
    monkeypatch.setattr(taskfs_helper, 'serve', fail)
    assert taskfs_helper.main() == code
    captured = capsys.readouterr()
    assert json.loads(captured.out)['ready'] is False
    assert json.loads(captured.err)['taskfs_error'] == kind


def test_wrapper_rejects_close_action_before_canonical_work(monkeypatch, capsys):
    monkeypatch.setattr(taskfs_helper.sys, 'argv', ['taskfs_helper.py', 'close'])
    monkeypatch.setattr(taskfs_helper, 'serve', lambda: pytest.fail('close uses original canonical CLI'))
    assert taskfs_helper.main() == 70
    assert json.loads(capsys.readouterr().err)['type'] == 'TaskFSIdentityError'
