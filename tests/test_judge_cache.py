import hashlib
import hmac
import json
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import SecretStr

from app import judge_bridge, judge_cache as cache
from app.config import get_settings
from test_judge_bridge import fixture_data

SECRET = "e" * 32
JOB = "a" * 32


@pytest.fixture
def enable(monkeypatch):
    monkeypatch.setattr(cache, "DISK_FLOOR", 0)
    settings = get_settings()
    monkeypatch.setattr(settings, "core_judge_api_url", "https://judge.test/api")
    monkeypatch.setattr(settings, "core_judge_token", SecretStr(SECRET))
    monkeypatch.setattr(settings, "core_admin_token", SecretStr("X"*32))
    monkeypatch.setattr(settings, "judge_cache_enabled", True)
    return settings


def url(checksum, member, ttl=100):
    until = int(time.time()) + ttl
    payload = f"editor-cache-v1\n{JOB}\n{checksum}\n{member}\n{until}".encode()
    key = hmac.digest(SECRET.encode(), payload, "sha256").hex()
    return f"/api/internal/judge-cache/{checksum}/{member}?job={JOB}&until={until}&ticket={key}"


def test_compact_submission_and_direct_node_download(problem, client, enable, tmp_path):
    pipeline = fixture_data(problem, tmp_path)
    tests = pipeline.result["testsets"]["tests"]
    path, _ = judge_bridge.archive(pipeline, "main.cpp", "tests", tests, 0)
    with zipfile.ZipFile(path) as z:
        manifest = json.loads(z.read("manifest.json"))
        assert "blobs/" + manifest["source"]["sha256"] in z.namelist()
        member = tests[0]["input_sha"]
        assert "blobs/" + member not in z.namelist()
    info = manifest["editor_bundle"]
    sha = info["sha256"]
    download = url(sha, sha)
    response = client.get(download)
    assert response.status_code == 200 and len(response.content) == info["size"]
    assert hashlib.sha256(response.content).hexdigest() == sha
    assert hashlib.sha256(client.get(url(sha, member)).content).hexdigest() == member
    assert client.get(download.replace(sha + "?", member + "?")).status_code == 404
    assert client.get(url(sha, sha, -1)).status_code == 404
    assert client.get(download.split("?")[0]).status_code == 404
    assert client.get("/api/internal/core-admin/judge-cache").status_code == 401
    endpoint = "/api/internal/core-admin/judge-cache?q=" + problem
    data = client.get(endpoint, headers={"Authorization": "Bearer " + "X"*32}).json()
    assert data["total"] == 1 and data["items"][0]["key"] == sha
    assert "ticket=" not in json.dumps(data)
    cache.release(manifest["operation_id"])


def test_tiering_concurrency_pins_and_expiry(tmp_path, monkeypatch, client, enable):
    monkeypatch.setattr(enable, "data_dir", tmp_path)
    monkeypatch.setattr(cache.archive, "archive_root", lambda _: tmp_path / "cold")
    source = tmp_path / "file"
    source.write_bytes(b"input")
    sha = hashlib.sha256(b"input").hexdigest()
    manifest = {"testcases": [{"input_sha": sha, "answer_sha": sha}], "resources": [], "project_id": JOB}
    def prepare(i):
        return cache.prepare(dict(manifest, operation_id=str(i)), {sha: source}, "Sample")
    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(prepare, range(4)))
    assert all(v == values[0] for v in values)
    assert cache.inventory("all", "sample", 1)["total"] == 1
    digest = values[0]["sha256"]
    def age(days):
        with cache.index() as db:
            db.execute("UPDATE bundles SET used=?", (int(time.time()) - days*86400,))
        cache.maintain(lambda: False)
    age(31)
    assert cache.inventory("ready", "", 1)["total"] == 1
    for i in range(4):
        cache.release(str(i))
    age(2)
    assert cache.inventory("cold", "", 1)["total"] == 1
    assert client.get(url(digest, sha)).content == b"input"
    assert prepare(4) == values[0]
    assert cache.inventory("ready", "", 1)["total"] == 1
    cache.release("4")
    age(31)
    assert cache.inventory("all", "", 1)["total"] == 0
    assert client.get(url(digest, sha)).status_code == 404


def test_refuse_unverified_member_and_preserve_disk_reserve(tmp_path, monkeypatch, enable):
    monkeypatch.setattr(enable, "data_dir", tmp_path)
    sha = "a"*64
    manifest = {"testcases": [{"input_sha": sha, "answer_sha": sha}], "resources": [],
                "project_id": JOB, "operation_id": JOB}
    path = tmp_path / "data"
    path.write_bytes(b"bad")
    with pytest.raises(ValueError, match="changed"):
        cache.prepare(manifest, {sha: path})
    monkeypatch.setattr(cache, "DISK_FLOOR", 1 << 60)
    with pytest.raises(OSError, match="capacity"):
        cache.prepare(manifest, {sha: path})
    assert cache.inventory("all", "", 1)["total"] == 0


@pytest.mark.parametrize("batch", [False, True])
def test_tool_task_lifetime(batch, enable, monkeypatch, tmp_path, client):
    from app import core_judge
    monkeypatch.setattr(enable, "data_dir", tmp_path)
    path = tmp_path / "package"
    path.write_bytes(b"sample package")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    requests = []
    monkeypatch.setattr(core_judge, "request", lambda *args, **kw: requests.append((args, kw)))
    extra = dict(task_type="editor-tool-batch-v1", command_count=2) if batch else {}
    core_judge.task_submit(path, digest, JOB, "runtime", "stress", **extra)
    (args, kw), = requests
    assert args == ("POST", "/jobs")
    assert kw["payload"]["assignment"]["input_url"] == "editor-task://" + digest
    assert client.get(url(digest, digest)).content == path.read_bytes()
    assert cache.inventory("all", "", 1)["ssd"]["used"] == path.stat().st_size
    cache.release_task(digest)
    assert client.get(url(digest, digest)).status_code == 404
    with pytest.raises(ValueError):
        cache.publish_task(path, "b"*64)
    assert cache.inventory("all", "", 1)["ssd"]["used"] == 0


def test_ssd_only_eviction_keeps_pinned_inputs(tmp_path, monkeypatch, enable):
    monkeypatch.setattr(enable, "data_dir", tmp_path)
    monkeypatch.setattr(enable, "judge_cache_ssd_bytes", 13000)
    monkeypatch.setattr(cache.archive, "archive_root", lambda _: None)

    def prepare(i):
        payload = bytes([i]) * 6000
        digest = hashlib.sha256(payload).hexdigest()
        path = tmp_path / digest
        path.write_bytes(payload)
        return cache.prepare({"testcases": [{"input_sha": digest, "answer_sha": digest}], "resources": [],
                              "project_id": JOB, "operation_id": str(i)}, {digest: path})

    first = prepare(1)
    with pytest.raises(OSError):
        prepare(2)
    assert cache.inventory("all", "", 1)["items"][0]["key"] == first["sha256"]
    cache.release("1")
    second = prepare(2)
    row, = cache.inventory("all", "", 1)["items"]
    assert row["key"] == second["sha256"]
    assert not (cache.root("ssd") / (first["sha256"] + ".zip")).exists()


def test_unconfirmed_task_expires_and_legacy_core_warmup_is_disabled(tmp_path, monkeypatch, enable):
    from app import prepared_judging
    import os
    monkeypatch.setattr(enable, "data_dir", tmp_path)
    assert not prepared_judging.shared_warmup_enabled()
    path = tmp_path / "payload"
    path.write_bytes(b"temporary")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    cache.publish_task(path, digest)
    target = cache.root("ssd") / (digest + ".task")
    cache.maintain(lambda: False)
    assert target.is_file()
    expired = time.time() - enable.job_timeout_seconds - 3700
    os.utime(target, (expired, expired))
    cache.maintain(lambda: False)
    assert not target.exists()
