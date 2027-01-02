import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

HELPER = Path(__file__).parents[1] / "deploy/configure-problems.py"
SECRET = "independent-problems-provisioning-key-0123456789"


@pytest.fixture
def provision(tmp_path):
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    environment = config / "editor.env"
    environment.write_text("EDITOR_INGRESS_CIDR=192.0.2.0/24\nEDITOR_AUTH_MODE=sso\nEDITOR_SSO_CLIENT_SECRET=keep-existing-secret\n# retain this comment\n")
    environment.chmod(0o600)
    staging = tmp_path / "staging"
    staging.mkdir(mode=0o700)
    source = staging / "editor-problems.env"
    supplied = {
        "EDITOR_PROBLEMS_API_URL": "http://192.0.2.138:8073/api",
        "EDITOR_PROBLEMS_PUBLIC_ORIGIN": "https://problems.zoj.kr",
        "EDITOR_PROBLEMS_BRIDGE_SECRET": SECRET,
        "EDITOR_PROBLEMS_ALLOW_PRIVATE_HTTP": "true",
    }
    source.write_text("\n".join(key + "=" + value for key, value in supplied.items()) + "\n")
    source.chmod(0o600)
    return environment, source, tmp_path / "receipt.json"


def call(paths, action):
    environment, source, receipt = paths
    return subprocess.run([sys.executable, str(HELPER), action, "--environment", str(environment),
                           "--staging", str(source), "--receipt", str(receipt)], capture_output=True, text=True)


def test_allowlisted_stage_is_private_consumed_and_recoverable(provision):
    environment, source, receipt = provision
    original = environment.read_text()
    staged = call(provision, "stage")
    assert staged.returncode == 0, staged.stderr
    assert not source.exists()
    assert "EDITOR_AUTH_MODE=sso\n" in environment.read_text()
    assert "# retain this comment\n" in environment.read_text()
    assert "EDITOR_PROBLEMS_CA_FILE=\n" in environment.read_text()
    assert environment.stat().st_mode & 0o777 == 0o600
    record = json.loads(receipt.read_text())
    assert SECRET not in receipt.read_text() + staged.stdout + staged.stderr
    assert Path(record["backup"]).read_text() == original
    assert Path(record["backup"]).stat().st_mode & 0o777 == 0o600
    restored = call(provision, "rollback")
    assert restored.returncode == 0 and environment.read_text() == original
    assert not receipt.exists()


def test_finish_keeps_new_settings_and_retained_protected_backup(provision):
    environment, _, receipt = provision
    assert call(provision, "stage").returncode == 0
    record = json.loads(receipt.read_text())
    changed = environment.read_text()
    assert call(provision, "finish").returncode == 0
    assert environment.read_text() == changed and not receipt.exists()
    assert Path(record["backup"]).exists()


@pytest.mark.parametrize("change", [
    "EDITOR_SESSION_SECRET=must-not-import\n",
    "EDITOR_PROBLEMS_BRIDGE_SECRET=duplicate-key\n",
    "EDITOR_PROBLEMS_API_URL=http://169.254.169.254/api\n",
    "EDITOR_PROBLEMS_BRIDGE_SECRET=$(touch /tmp/never-execute-zoj)\n",
])
def test_unknown_duplicate_or_shell_values_are_rejected_without_mutation(provision, change):
    environment, source, receipt = provision
    original = environment.read_text()
    source.write_text(source.read_text() + change)
    result = call(provision, "stage")
    assert result.returncode != 0
    assert environment.read_text() == original and not receipt.exists() and source.exists()
    assert SECRET not in result.stdout + result.stderr


def test_validation_rejects_public_http_and_reused_keys(provision):
    environment, source, receipt = provision
    original = environment.read_text()
    supplied = source.read_text()
    for invalid in (
        supplied.replace("http://192.0.2.138:8073/api", "http://problems.zoj.kr:8073/api"),
        supplied.replace(SECRET, "keep-existing-secret"),
        supplied.replace("https://problems.zoj.kr", "https://other.zoj.kr"),
    ):
        source.write_text(invalid)
        assert call(provision, "stage").returncode != 0
        assert environment.read_text() == original and not receipt.exists()


def test_receipt_compare_and_swap_preserves_newer_manual_settings(provision):
    environment, _, receipt = provision
    assert call(provision, "stage").returncode == 0
    environment.write_text(environment.read_text() + "EDITOR_RUNTIME_REVISION=newer-manual-value\n")
    current = environment.read_text()
    result = call(provision, "rollback")
    assert result.returncode != 0 and environment.read_text() == current and receipt.exists()


def test_absent_staging_is_a_noop_for_all_existing_deployments(provision):
    environment, source, receipt = provision
    source.unlink()
    original = environment.read_text()
    assert call(provision, "stage").returncode == 0
    assert environment.read_text() == original and not receipt.exists()


def test_unrelated_unquoted_spaces_and_json_are_preserved_verbatim(provision):
    environment, _, _ = provision
    retained = (
        'EDITOR_SERVICE_DISPLAY_NAME=ZOJ Editor production platform\n'
        'EDITOR_PUBLIC_SETTINGS={"label": "production editor", "workers": 2}\n'
        'EDITOR_UNRELATED_VALUE=multiple unquoted words # keep this comment\n'
    )
    environment.write_text(environment.read_text() + retained)
    original = environment.read_text()
    result = call(provision, "stage")
    assert result.returncode == 0, result.stderr
    assert retained in environment.read_text()
    assert SECRET not in result.stdout + result.stderr
    assert call(provision, "rollback").returncode == 0
    assert environment.read_text() == original


def test_duplicate_existing_credential_keys_still_fail_without_mutation(provision):
    environment, source, receipt = provision
    environment.write_text(environment.read_text() + 'EDITOR_SSO_CLIENT_SECRET=another-credential-value\n')
    original = environment.read_text()
    result = call(provision, "stage")
    assert result.returncode != 0
    assert environment.read_text() == original and source.exists() and not receipt.exists()
    assert 'duplicate keys' in result.stderr


def test_quoted_and_unquoted_existing_credentials_are_checked_for_key_reuse(provision):
    environment, source, receipt = provision
    for value in (SECRET, "'" + SECRET + "'", '"' + SECRET + '"'):
        original = 'EDITOR_INGRESS_CIDR=192.0.2.0/24\nEDITOR_SSO_CLIENT_SECRET=' + value + '\n'
        environment.write_text(original)
        result = call(provision, "stage")
        assert result.returncode != 0
        assert environment.read_text() == original and source.exists() and not receipt.exists()
        assert 'must not reuse' in result.stderr and SECRET not in result.stderr
