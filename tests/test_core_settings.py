import os
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "deploy/core_settings.py"
LEGACY = ("EDITOR_AUTH_MODE=sso\nEDITOR_SSO_CLIENT_SECRET=" + "s" * 32
          + "\nEDITOR_ZOJ_API_URL=https://legacy.test/api\nEDITOR_ZOJ_BRIDGE_SECRET=" + "l" * 32 + "\n")
CORE = {"EDITOR_CORE_JUDGE_API_URL": "https://core.test:6443/api", "EDITOR_CORE_JUDGE_TOKEN": "c" * 32}


def run(action, path, overrides=None):
    return subprocess.run([sys.executable, SCRIPT, action, path], env={**os.environ, **CORE, **(overrides or {})},
                          capture_output=True, text=True)


def test_stage_and_restore_judge_without_changing_login(tmp_path):
    path = tmp_path / "editor.env"
    path.write_text(LEGACY)
    checked = run("check-judge", path)
    assert checked.returncode == 0
    assert path.read_text() == LEGACY
    assert list(tmp_path.iterdir()) == [path]

    staged = run("stage-judge", path)
    assert staged.returncode == 0
    assert CORE["EDITOR_CORE_JUDGE_TOKEN"] not in staged.stdout
    assert path.read_text().startswith(LEGACY)
    assert "EDITOR_CORE_JUDGE_CA_FILE='/certs/core-judge-ca.crt'\n" in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600
    backups = list(tmp_path.glob("editor.env.before-judge.*"))
    assert len(backups) == 1 and backups[0].read_text() == LEGACY
    assert backups[0].stat().st_mode & 0o777 == 0o600

    restored = run("prepare-legacy-judge", path)
    assert restored.returncode == 0
    assert path.read_text() == (LEGACY + "EDITOR_CORE_JUDGE_API_URL=''\nEDITOR_CORE_JUDGE_TOKEN=''\n"
                                "EDITOR_CORE_JUDGE_CA_FILE=''\n")


@pytest.mark.parametrize("invalid", [
    {"EDITOR_CORE_JUDGE_API_URL": "http://core.test:6443/api"},
    {"EDITOR_CORE_JUDGE_API_URL": "https://core.test/api?redirect=1"},
    {"EDITOR_CORE_JUDGE_TOKEN": "s" * 32},
])
def test_judge_stage_refuses_invalid_private_settings(tmp_path, invalid):
    path = tmp_path / "editor.env"
    path.write_text(LEGACY)
    failed = run("stage-judge", path, invalid)
    assert failed.returncode != 0
    assert "private values were not logged" in failed.stderr
    assert all(value not in failed.stderr for value in invalid.values())
    assert path.read_text() == LEGACY
