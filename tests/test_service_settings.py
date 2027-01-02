from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("value,expected", [
    ("", "127.0.0.1/32"), ('"192.0.2.0/24"', "192.0.2.0/24"),
    ("192.0.2.5/32", "192.0.2.5/32"), ("0.0.0.0/0", None),
    ("192.0.2.0/24; allow all;", None), ("192.0.2.0/23", None),
    ("192.0.2.0/24\nEDITOR_INGRESS_CIDR=192.0.2.0/24", None),
])
def test_scope_render(tmp_path, value, expected):
    env = tmp_path / "settings"
    env.write_text(f"UNRELATED=do-not-copy\nEDITOR_INGRESS_CIDR={value}\n")
    result = subprocess.run([sys.executable, str(Path(__file__).parents[1] / "deploy/service_settings.py"),
                             str(env)], text=True, capture_output=True)
    assert "do-not-copy" not in result.stdout + result.stderr
    if expected is None:
        assert result.returncode and not result.stdout
    else:
        assert result.returncode == 0
        assert f"allow {expected};" in result.stdout and "deny all;" in result.stdout
