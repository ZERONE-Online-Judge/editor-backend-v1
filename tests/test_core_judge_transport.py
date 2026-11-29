from types import SimpleNamespace

from app import core_judge, judge_bridge


def test_common_capabilities_keep_editor_admission_contract(monkeypatch):
    monkeypatch.setattr(core_judge, "enabled", lambda: True)
    monkeypatch.setattr(core_judge, "request", lambda *_a, **_kw: {
        "protocol": "editor-execute-v1", "online_nodes": 2, "runtime_revision": "core-test",
        "reference_output_online_nodes": 1, "subtask_online_nodes": 1,
    })
    def unexpected(*_a, **_kw):
        raise AssertionError("Contest API used in Core Judge mode")
    monkeypatch.setattr(judge_bridge, "remote", unexpected)
    value = judge_bridge.capabilities(None)
    assert value["execution"] == {"protocol": "editor-execute-v1", "online_nodes": 2,
                                  "runtime_revision": "core-test", "reference_output_online_nodes": 1, "subtask_online_nodes": 1}
    assert value["reference_output_protocol"] == "editor-reference-output-v1"


def test_common_snapshots_keep_verdict_and_reference_bytes(monkeypatch, tmp_path):
    path = tmp_path / "operation.judge.zip"
    path.write_bytes(b"synthetic snapshot")
    monkeypatch.setattr(core_judge, "get_settings", lambda: SimpleNamespace(runtime_revision="fallback"))
    replies = iter([
        {"id": "operation", "status": "completed", "result_available": True},
        {"id": "operation", "status": "completed", "result_available": True, "execution_revision": "core-test"},
        {"result": {"final_status": "accepted", "testcase_results": [{"index": 1, "final_status": "accepted", "output_base64": "eAo="}]}},
    ])
    calls = []
    def request(method, address, **kwargs):
        calls.append((method, address, kwargs))
        return next(replies)
    monkeypatch.setattr(core_judge, "request", request)
    result = core_judge.snapshot_submit(path)
    assert calls[0] == ("POST", "/snapshots/operation", {"package": path})
    assert calls[-1][:2] == ("GET", "/jobs/operation/result")
    assert result["status"] == "accepted" and result["runtime_revision"] == "core-test"
    assert result["result"]["testcase_results"][0]["output_size"] == 2
