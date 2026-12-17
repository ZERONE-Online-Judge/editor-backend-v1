"""Exercise the real Editor export and judge snapshot with the same actor."""
import json
import os
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi import HTTPException

from app import judge_bridge as bridge
from app.config import get_settings
from app.db import SessionLocal
from app.domain import document_hash
from app.judge_catalog import runtime_profile_id
from app.storage import put_blob
from app.zoj_package import build_zoj_package, check_compatibility
from test_judge_bridge import fixture_data

ACTOR = b'''#include "testlib.h"
int main(int argc, char **argv) {
    registerInteraction(argc, argv);
    long long a=inf.readLong(), b=inf.readLong();
    std::cout << a << " " << b << std::endl;
    long long result=ouf.readLong();
    if(result!=a+b) quitf(_wa, "incorrect sum");
    tout << result << std::endl;
    quitf(_ok, "correct");
}
'''


def fixture(problem, tmp_path):
    p = fixture_data(problem, tmp_path)
    doc = p.doc
    doc["info"]["interactive"] = True
    doc["interactor"] = "dialogue.cpp"
    with SessionLocal() as db:
        doc["files"]["dialogue.cpp"] = {
            "name": "dialogue.cpp", "kind": "source", "roles": ["interactor"],
            "language": "cpp17", **put_blob(db, problem, ACTOR)}
        db.commit()
    doc["statements"]["korean"]["interaction"] = "두 수를 받은 뒤 합을 출력하고 버퍼를 비운다."
    doc["testsets"]["tests"]["tests"]["1"].update(
        statement_input="1 2\n", statement_output="3\n", verify_statement_io=False)
    p.job.options.update(statement_language="korean", verify=True, export_format="zoj")
    p.job.document = doc
    p.job.revision = 0
    p.job.document_hash = document_hash(doc)
    return p


def test_interactor_travels_in_both_archives(problem, tmp_path):
    p = fixture(problem, tmp_path)
    bridge.compatible(p.doc, p.job.options, "verify")
    tests = p.result["testsets"]
    path, _ = bridge.archive(p, "main.cpp", "tests", tests["tests"], 0)
    build_zoj_package(p.job, tests)
    problem_zip = get_settings().data_dir / "packages" / (p.job.id + ".zip")
    with ZipFile(path) as snapshot, ZipFile(problem_zip) as package:
        assignment = json.loads(snapshot.read("manifest.json"))
        manifest = json.loads(package.read("manifest.json"))
        resource, = [r for r in assignment["resources"] if r["role"] == "interactor"]
        actor, = [a for a in manifest["assets"] if a["category"] == "package-files/interactor"]
        assert actor["runtime_profile_id"] == resource["runtime_profile_id"] == runtime_profile_id("cpp17")
        assert package.read(actor["file"]) == snapshot.read("blobs/" + resource["sha256"]) == ACTOR
        assert "인터랙션" in manifest["problem"]["statement"]
    if dest := os.getenv("ZOJ_INTERACTIVE_FIXTURES"):
        (Path(dest) / "package.zip").write_bytes(problem_zip.read_bytes())
        (Path(dest) / "snapshot.zip").write_bytes(path.read_bytes())


@pytest.mark.parametrize("name", ["", "validator.cpp", "missing.cpp"])
def test_missing_or_conflicting_actor_is_not_a_batch_problem(problem, tmp_path, name):
    p = fixture(problem, tmp_path)
    p.doc["interactor"] = name
    with pytest.raises(HTTPException, match="Interactor"):
        bridge.compatible(p.doc, p.job.options, "verify")
    with pytest.raises(HTTPException, match="Interactor"):
        check_compatibility(p.doc, p.job.options)


def test_disabled_actor_has_no_execution_role(problem, tmp_path):
    p = fixture(problem, tmp_path)
    p.doc["info"]["interactive"] = False
    _, files = bridge.judge_files(p, "main.cpp")
    assert all(item["role"] != "interactor" for item in files)
    build_zoj_package(p.job, p.result["testsets"])
    with ZipFile(get_settings().data_dir / "packages" / (p.job.id + ".zip")) as package:
        manifest = json.loads(package.read("manifest.json"))
        assert not any(a["category"] == "package-files/interactor" for a in manifest["assets"])


@pytest.mark.parametrize("field", ["statement_input", "statement_output"])
def test_never_fall_back_to_jury_data_in_public_examples(problem, tmp_path, field):
    p = fixture(problem, tmp_path)
    t = p.result["testsets"]["tests"][0]
    t.update(sample=True)
    t[field] = None
    with pytest.raises(ValueError, match="표시용"):
        build_zoj_package(p.job, p.result["testsets"])


def test_paired_reference_does_not_generate_or_expose_the_answer(monkeypatch):
    from types import SimpleNamespace
    from app import stress_judging
    from app.pipeline import Pipeline
    marker = object()
    p = SimpleNamespace(native_reference=True, doc={"info": {"interactive": True}}, verification=marker)

    def paired(proxy, name, content, answer, *, preparation):
        assert preparation and proxy.verification is None
        assert (name, content, answer) == ("main.cpp", b"1 2", b"hidden")
        return "AC", {"output": b"transcript"}

    monkeypatch.setattr(stress_judging, "run", paired)
    assert Pipeline.run_solution(p, "main.cpp", b"1 2", b"hidden", preparation=True)[0] == "AC"
    assert p.verification is marker


def test_editor_job_checks_for_a_paired_agent_before_spending_work(owner, problem, tmp_path, monkeypatch):
    from app.db import Problem, Revision
    p = fixture(problem, tmp_path)
    with SessionLocal() as db:
        from app.demo import populate
        populate(db, db.get(Problem, problem))
        db.get(Problem, problem).document = p.doc
        db.get(Revision, (problem, 0)).document = p.doc
        db.commit()
    caps = dict(runtime_revision="judge", reference_output_protocol="editor-reference-output-v1",
                reference_output_online_nodes=1, interactive_protocol="zoj-judge-interactive-v1",
                interactive_online_nodes=0, reference_batch_protocol="editor-reference-batch-v1",
                reference_batch_online_nodes=1,
                execution=dict(protocol="editor-execute-v1", online_nodes=1, runtime_revision="tools"))
    monkeypatch.setattr(bridge, "capabilities", lambda user: caps)
    state = owner.get(f"/api/problems/{problem}").json()
    request = {"kind": "verify", "version": state["version"], "options": {"execution_backend": "zoj"}}
    route = f"/api/problems/{problem}/jobs"
    pending = owner.post(route, json=request)
    assert pending.status_code == 503 and pending.json()["error"]["code"] == "interactive_agents_unavailable", pending.text
    caps["interactive_online_nodes"] = 1
    queued = owner.post(route, json=request)
    assert queued.status_code == 202, queued.text
    assert not queued.json()["options"].get("reference_batch_protocol")


def test_stress_reference_plays_once_and_keeps_transcript_private(problem, tmp_path, monkeypatch):
    import hashlib
    import threading
    from app import stress_judging

    p = fixture(problem, tmp_path)
    p.job.kind = "stress"
    p.result_lock = threading.RLock()
    p.stress_judge_budget = threading.BoundedSemaphore(1)
    p.blob = lambda data: hashlib.sha256(data).hexdigest()
    p.run_solution = lambda *args, **kwargs: pytest.fail("reference played twice")
    calls = []

    def batch(*args):
        calls.append(args)
        return dict(id="test", node_name="paired", agent_version="0.5.0",
                    runtime_revision="A", status="accepted", cases=[dict(
                        verdict="AC", cpu_ms=4, wall_ms=6, memory_kb=300,
                        comment="", actual_sha="a" * 64)])

    monkeypatch.setattr(stress_judging, "run_batch", batch)
    monkeypatch.setattr(stress_judging, "read_blob", lambda _: b"private")
    verdict, result = stress_judging.run(p, "main.cpp", b"secret", None)
    assert verdict == "AC" and len(calls) == 1
    assert calls[0][4][0]["answer_sha"] == p.blob(b"")
    assert result["output"] == b"" and result["actual_output"] == b"private"
