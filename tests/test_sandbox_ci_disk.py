"""CI admission is checked after builds, without changing execution limits."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('sandbox_disk_preflight', ROOT/'deploy/check_sandbox_disk.py')
preflight = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preflight)


def test_exact_binary_units_preserve_four_invocation_policy():
    assert preflight.CONCURRENT_INVOCATIONS == 4
    assert preflight.required_bytes() == 30 * 1024**3 == 32212254720
    assert preflight.required_bytes() // 1024 == 31457280


@pytest.mark.parametrize(('difference','expected'), [(-1,False),(0,True),(1,True)])
def test_available_space_boundary_is_exact(monkeypatch,difference,expected):
    monkeypatch.setattr(preflight,'available_bytes',lambda _:preflight.required_bytes()+difference)
    result=preflight.check([Path('/synthetic')])
    assert result['passed'] is expected and result['required_gib']==30


def test_insufficient_trusted_spool_filesystem_also_blocks_actuals(monkeypatch):
    monkeypatch.setattr(preflight,'available_bytes',lambda p:preflight.required_bytes() if p.name=='docker' else 1)
    result=preflight.check([Path('/docker'),Path('/checkout')])
    assert not result['passed'] and len(result['filesystems'])==2


def test_statvfs_uses_available_blocks_not_root_reserved_blocks(monkeypatch):
    monkeypatch.setattr(preflight.os,'statvfs',lambda _:SimpleNamespace(f_bavail=7,f_bfree=99999,f_frsize=4096))
    assert preflight.available_bytes('/synthetic')==7*4096


def test_capacity_failure_is_explicit_before_any_sandbox(monkeypatch,capsys):
    monkeypatch.setattr(preflight,'docker_root',lambda:Path('/docker'))
    monkeypatch.setattr(preflight,'available_bytes',lambda _:30*1000**3)
    assert preflight.main()==1
    output=capsys.readouterr()
    assert '30 GiB' in output.err and 'No sandbox was started' in output.err
    assert '"passed": false' in output.out


def test_workflow_orders_post_build_preflight_before_actual_sdk_tests():
    source=(ROOT/'.github/workflows/ci.yml').read_text()
    helper=source.index('docker build -t zoj-editor-taskfs:v1 -f taskfs/Dockerfile .')
    check=source.index('python deploy/check_sandbox_disk.py')
    actual=source.index('RUN_SANDBOX_TESTS=1 pytest -q -m sandbox')
    assert helper<check<actual
