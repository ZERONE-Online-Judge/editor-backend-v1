"""The sandbox gate must default to a full run when its evidence is incomplete."""
from datetime import datetime, timezone
from pathlib import Path
import subprocess

import pytest
import yaml

from deploy import sandbox_ci_policy as policy

NOW = datetime(2027, 1, 2, tzinfo=timezone.utc)
BASE, HEAD = "a" * 40, "b" * 40


def test_only_expensive_steps_are_conditional():
    jobs = yaml.safe_load(Path(policy.WORKFLOW).read_text())["jobs"]
    steps = jobs["test"]["steps"]
    assert {s.get("name") for s in steps if s.get("if") == policy.GATE} == (
        policy.REQUIRED | {"Reserve disk for the pinned toolchains"}
    )
    assert all("if" not in s for s in steps if s.get("name") not in policy.REQUIRED
               and s.get("name") not in {"Reserve disk for the pinned toolchains", "Preserve helper integration evidence"})
    assert any(s.get("run") == "pytest -q" for s in steps)
    assert "if" not in jobs["blue-green-smoke"]
    assert set(jobs["deploy"]["needs"]) == {"test", "blue-green-smoke"}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    policy.git("init", "-q")
    policy.git("config", "user.name", "CI")
    policy.git("config", "user.email", "ci@example.org")
    policy.git("commit", "-qm", "Initial", "--allow-empty")
    base = policy.git("rev-parse", "HEAD").strip()

    def change(**changes):
        for key, value in changes.items():
            path = Path(key)
            path.parent.mkdir(exist_ok=True, parents=True)
            if value is None:
                path.unlink()
            else:
                path.write_text(value)
        policy.git("add", "-A")
        policy.git("commit", "-qm", "Change")
        return policy.git("rev-parse", "HEAD").strip()
    return base, change


def test_compare_against_full_run_not_last_push(repo):
    base, change = repo
    safe = change(**{"docs/guide.md": "docs", "app/zoj_problems.py": "# UI fields"})
    assert policy.compatible(base, safe)
    changes = ["runner/Dockerfile", "app/sandbox.py", "taskfs/Dockerfile", "requirements.txt",
               "tests/test_new_tool.py", "deploy/compose.yaml", "app/new_module.py", "app/judge_catalog.py"]
    for path in changes:
        newer = change(**{path: "change"})
        assert not policy.compatible(safe, newer)
        safe = newer
    renamed = change(**{"app/new_module.py": None, "app/zoj_problems.py": "change"})
    assert not policy.compatible(safe, renamed)
    assert not policy.compatible(base, change(**{"README.md": "latest"}))


def test_ci_changes_and_new_sandbox_markers_need_full_verification(repo):
    _, change = repo
    workflow = "jobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest -m sandbox\n"
    base = change(**{policy.WORKFLOW: workflow, "tests/test_zoj_problems.py": "# ordinary"})
    next_sha = change(**{policy.WORKFLOW: workflow.replace("pytest", "python -m pytest")})
    assert not policy.compatible(base, next_sha)
    final = change(**{"tests/test_zoj_problems.py": "@pytest.mark.sandbox"})
    assert not policy.compatible(next_sha, final)


@pytest.fixture
def evidence(monkeypatch):
    runs, jobs = [], {}
    for i in (22, 21):
        runs.append(dict(id=i, head_branch="main", head_sha=BASE, path=policy.WORKFLOW,
                         head_repository={"full_name": policy.REPO}, repository={"full_name": policy.REPO},
                         conclusion="success", event="push", created_at=NOW.isoformat()))
        steps = [dict(name=name, conclusion="skipped" if i == 22 else "success") for name in policy.REQUIRED]
        jobs[i] = dict(name="test", head_sha=BASE, conclusion="success", steps=steps)

    def api(endpoint):
        if endpoint.startswith("workflows/"):
            return {"workflow_runs": runs}
        return {"jobs": [jobs[int(endpoint.split("/")[1])]]}
    monkeypatch.setattr(policy, "api", api)
    monkeypatch.setattr(policy, "compatible", lambda base, head: (base, head) == (BASE, HEAD))
    return runs, jobs


def test_quick_run_is_never_evidence(evidence):
    _, jobs = evidence
    assert policy.find_proof(HEAD, NOW) == 21
    jobs[21]["steps"].pop()
    assert policy.find_proof(HEAD, NOW) is None


@pytest.mark.parametrize("bad", [
    {"event": "pull_request"}, {"head_branch": "topic"}, {"path": ".github/workflows/other.yml"},
    {"conclusion": "failure"}, {"head_repository": {"full_name": "other/repo"}},
    {"created_at": "2026-12-01T00:00:00Z"}, {"head_sha": HEAD},
])
def test_untrusted_or_stale_run_cannot_suppress_tests(evidence, bad):
    runs, _ = evidence
    runs[1].update(bad)
    assert policy.find_proof(HEAD, NOW) is None


@pytest.mark.parametrize("event", ["workflow_dispatch", "push"])
def test_manual_or_unavailable_history_runs_everything(tmp_path, monkeypatch, event):
    def fail(*args):
        assert event == "push"
        raise subprocess.TimeoutExpired("gh", 12)

    monkeypatch.setattr(policy, "find_proof", fail)
    for key, value in dict(GITHUB_EVENT_NAME=event, GITHUB_REPOSITORY=policy.REPO, GITHUB_SHA=HEAD,
                           GITHUB_OUTPUT=str(tmp_path / "result"), GITHUB_STEP_SUMMARY=str(tmp_path / "summary")).items():
        monkeypatch.setenv(key, value)
    policy.main()
    assert (tmp_path / "result").read_text().strip() == "reuse=false"


def test_host_backup_observer_is_separate_from_execution(repo):
    base, change = repo
    assert policy.compatible(base, change(**{"deploy/backup/editor_backup.py": "# host counters"}))
    assert not policy.compatible(base, change(**{"app/worker.py": "# worker"}))
