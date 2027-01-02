"""Reuse a recent full Editor sandbox check only for reviewed non-runtime changes."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess

import yaml

REPO = "ZERONE-Online-Judge/editor-backend-v1"
WORKFLOW = ".github/workflows/ci.yml"
# All other files, including new modules, execution tests, deps and Docker contexts,
# require a full check. A rename must pass for both the old and the new path.
NON_RUNTIME = {
    # Host-only backup observer. The Restic integration suite still runs.
    "deploy/backup/editor_backup.py", "tests/test_backup_tools.py",
    "README.md", "deploy/README.md", "deploy/sandbox_ci_policy.py",
    "tests/test_sandbox_ci_policy.py",
    "app/zoj_problems.py", "tests/test_zoj_problems.py", "tests/test_zoj_problems_integration.py",
    "app/access_mail_content.py", "tests/test_access_mail.py",
    "app/inbox.py", "tests/test_inbox.py", "app/admin_job_history.py", "tests/test_admin_job_history.py",
}
REQUIRED = {
    "Build isolated execution images", "Verify finite workspace disk capacity",
    "Execute real sandbox tests", "Verify four concurrent finite helpers",
}
GATE = "steps.sandbox_policy.outputs.reuse != 'true'"


def git(*args):
    return subprocess.check_output(["git", *args], timeout=15, text=True)


def recipe(sha):
    # Compare the actual commands, tool setup and runner across the rollout of
    # this guard. Only history access and the decision itself are immaterial.
    workflow = yaml.safe_load(git("show", f"{sha}:{WORKFLOW}"))
    job = workflow["jobs"]["test"]
    job.pop("permissions", None)
    steps = job["steps"] = [step for step in job["steps"] if step.get("id") != "sandbox_policy"]
    for step in steps:
        if step.get("uses") == "actions/checkout@v4":
            options = step.pop("with", {})
            options.pop("fetch-depth", None)
            options.pop("persist-credentials", None)
            if options:
                step["with"] = options
        if step.get("if") == GATE:
            del step["if"]
        if step.get("name") == "Preserve helper integration evidence":
            step.pop("if", None)
    return workflow.get("env"), workflow.get("defaults"), job


def compatible(base, head):
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (base, head)):
        return False
    if subprocess.run(["git", "merge-base", "--is-ancestor", base, head], timeout=15).returncode:
        return False
    paths = git("diff", "--name-only", "--no-renames", "-z", base, head).split("\0")
    for path in filter(None, paths):
        if path == WORKFLOW:
            if recipe(base) != recipe(head):
                return False
        elif path not in NON_RUNTIME and not (path.startswith("docs/") and path.endswith(".md")):
            return False
        elif path.startswith("tests/") and path != "tests/test_sandbox_ci_policy.py":
            for sha in (base, head):
                if re.search("sandbox|taskfs_integration", git("show", f"{sha}:{path}")):
                    return False
    return True


def api(endpoint):
    body = subprocess.check_output(
        ["gh", "api", f"repos/{REPO}/actions/{endpoint}"], timeout=12, text=True,
    )
    return json.loads(body)


def full_check(jobs, sha):
    tests = [j for j in jobs if j["name"] == "test" and j["head_sha"] == sha]
    if len(tests) != 1 or tests[0]["conclusion"] != "success":
        return False
    passed = {s["name"] for s in tests[0]["steps"] if s["conclusion"] == "success"}
    return REQUIRED <= passed


def find_proof(head, now):
    # A quick run never extends the lifetime of proof from an actual sandbox run.
    runs = api("workflows/ci.yml/runs?branch=main&status=success&per_page=20")["workflow_runs"]
    for run in runs:
        if (run["path"] != WORKFLOW or run["head_branch"] != "main"
                or run["event"] not in {"push", "workflow_dispatch"} or run["conclusion"] != "success"
                or run["head_repository"]["full_name"] != REPO or run["repository"]["full_name"] != REPO):
            continue
        if now - datetime.fromisoformat(run["created_at"]) > timedelta(days=7):
            continue
        sha = run["head_sha"]
        if not compatible(sha, head):
            continue
        jobs = api(f"runs/{int(run['id'])}/jobs?per_page=100")["jobs"]
        if full_check(jobs, sha):
            return run["id"]
    return None


def main():
    proof = None
    if os.environ["GITHUB_EVENT_NAME"] != "workflow_dispatch" and os.environ["GITHUB_REPOSITORY"] == REPO:
        try:
            proof = find_proof(os.environ["GITHUB_SHA"], datetime.now(timezone.utc))
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
            print(f"::warning::Cannot verify previous sandbox checks ({type(exc).__name__}).")
    message = (f"Reusing full sandbox checks from https://github.com/{REPO}/actions/runs/{proof}"
               if proof else "Running full sandbox checks.")
    print(message)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        print("reuse=" + ("true" if proof else "false"), file=output)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        print(message, file=summary)


if __name__ == "__main__":
    main()
