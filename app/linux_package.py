"""Package the exact Editor engine with standard-library offline adapters."""
import hashlib
import json
from pathlib import Path
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST

ROOT = Path(__file__).resolve().parent.parent


def environment(sandbox):
    script = '''import json,platform,subprocess
def version(command):
 try:
  result=subprocess.run(command,capture_output=True,text=True,timeout=3)
  return (result.stdout+result.stderr).strip()[:2048]
 except (OSError,subprocess.TimeoutExpired): return None
cpu=None
try:
 for line in open('/proc/cpuinfo'):
  if line.startswith(('model name','Hardware')): cpu=line.split(':',1)[1].strip();break
except OSError: pass
print(json.dumps({'machine':platform.machine(),'kernel':platform.release(),'cpu':cpu,'python':platform.python_version(),'gcc':version(['g++','--version']),'java':version(['java','-version']),'pypy':version(['pypy3','--version']),'kotlin':version(['kotlinc','-version']),'kotlin_jvm':version(['/usr/local/lib/zoj-jdk/bin/java','-version']),'sandbox_cpu_quota':1}))
'''
    result=sandbox.execute(sandbox.new_folder(),['python3','-c',script],cpu_ms=10000,memory_mb=512,output_bytes=16384,tool_kind="package-build")
    if result['status']!='ok' or result['exit_code']!=0:
        raise ValueError('재현 패키지의 실제 실행 환경 정보를 확인하지 못했습니다.')
    return json.loads(result['output'])


def add(archive, job, report):
    report=report or {}
    runtime=report.get('preparation_runtime') or report.get('runtime',{})
    metadata={'format':'zoj-linux-replay-v1','revision':job.revision,'document_hash':job.document_hash,
              'catalog_id':CATALOG_ID, 'catalog_digest':CATALOG_DIGEST,
              'runtime':runtime,'measured_environment':report.get('replay_environment'),
              'execution_runs':report.get('execution_runs',[]),'verification_runtime':report.get('runtime',{}),'judging_limits':'ZOJ language limits including explicit overrides and disabled correction; offline execution has a distinct runtime',
              'verified_at_export':bool(report.get('verified',False))}
    archive.writestr('replay/environment.json',json.dumps(metadata,ensure_ascii=False,indent=2))
    archive.writestr('replay/original-results.json',json.dumps({k:report.get(k) for k in ['solutions','test_matrix','verified','unit_tests']},ensure_ascii=False))
    archive.write(ROOT/'replay/replay.py','replay/replay.py')
    archive.write(ROOT/'replay/support.py','replay/engine/support.py')
    archive.writestr('replay/engine/__init__.py','')
    sandbox=(ROOT/'app/sandbox.py').read_text()
    for module in ['config','db','schema','storage']:
        original=f'from .{module} import '
        assert original in sandbox
        sandbox=sandbox.replace(original,'from .support import ')
    archive.writestr('replay/engine/sandbox.py',sandbox)
    archive.write(ROOT/'app/language_limits.py','replay/engine/language_limits.py')
    archive.write(ROOT/'app/parallel.py','replay/engine/parallel.py')
    archive.write(ROOT/'app/workspace_registry.py','replay/engine/workspace_registry.py')
    for name in ['taskfs.py','taskfs_docker.py','taskfs_helper.py']:
        archive.write(ROOT/'app'/name,'replay/engine/'+name)
    archive.write(ROOT/'taskfs/Dockerfile','replay/taskfs/Dockerfile')
    for name in ['taskfs.py','workspace_registry.py','taskfs_helper.py']:
        archive.write(ROOT/'app'/name,'replay/taskfs/app/'+name)
    cleanup=(ROOT/'app/workspace_cleanup.py').read_text().replace('from .config import ', 'from .support import ')
    archive.writestr('replay/engine/workspace_cleanup.py',cleanup)
    archive.write(ROOT/'app/execution_protocol.py','replay/engine/execution_protocol.py')
    archive.write(ROOT/'app/zip_safety.py','replay/engine/zip_safety.py')
    archive.write(ROOT/'app/resources.py','replay/engine/resources.py')
    archive.write(ROOT/'app/runtime_policy.py','replay/engine/runtime_policy.py')
    archive.write(ROOT/'app/judge_catalog.py','replay/engine/judge_catalog.py')
    archive.write(ROOT/'app/go_cache_prog.py','replay/engine/go_cache_prog.py')
    expectations=(ROOT/'app/expectations.py').read_text().replace('from .domain import expanded_tests','from .support import expanded_tests')
    archive.writestr('replay/engine/expectations.py',expectations)
    for name in ['Dockerfile','execute.py','launch.c','install-zoj-runtimes.sh',
                 'runtime_policy.py','execution_protocol.py','judge_catalog.py','go_cache_prog.py','zip_safety.py','toolchains.lock.json',
                 'install-toolchains.py']:
        archive.write(ROOT/'runner'/name,'replay/runtime/'+name)
    for path in (ROOT/'runner/runtime-build').rglob('*'):
        if path.is_file() and '__pycache__' not in path.parts and path.suffix != '.pyc':
            archive.write(path,'replay/runtime/runtime-build/'+str(path.relative_to(ROOT/'runner/runtime-build')))
    for path in (ROOT/'vendor/testlib').iterdir():
        if path.is_file(): archive.write(path,'replay/vendor/testlib/'+path.name)
    archive.writestr('README-LINUX.txt',
        'ZOJ Editor Linux replay package\n\n'
        'Requirements: Python 3.10+ and a working local Docker engine. No API key, database, or Python packages are required.\n'
        'Problem programs execute only in network-disabled Docker sandboxes.\n\n'
        'If the recorded runtime image is present:\n  python3 replay/replay.py\n'
        'Or explicitly select a prepared compatible runtime image:\n  python3 replay/replay.py --image IMAGE_ID\n'
        'Runtime and trusted taskFS helper recipes are included. Prepare them while online if needed:\n  docker build -t zoj-editor-runtime:replay replay/runtime\n  docker build -t zoj-editor-taskfs:v1 replay/taskfs\n'
        'For an offline machine, export/load the prepared image with docker save / docker load before replay.\n'
        'The replay command itself never builds or pulls images. Use --helper-image to select a prepared helper image.\n'
        'Each invocation has a 4GiB disk taskFS with at most 65536 filesystem inodes. RAM /tmp128MiB and /dev/shm64MiB remain separate, each capped at 65536 inodes.\n'
        'Options: --solution NAME (repeatable), --testset NAME, --output PATH.\n'
        'Results default to replay-result.json. Exit 0 means scoped expected verdicts match; 1 means mismatch; 2 means an execution/configuration error.\n\n'
        'All generated tests, answers, sources, validator, checker, scope tags, and original results are included.\n'
        'The frozen Editor engine preserves its CPU, memory, Java, and resource policies. It is not the separate ZOJ contest-judge runtime.\n'
        'Inspect replay/environment.json and compare CPU, architecture, compiler versions, and image IDs before interpreting timing differences.\n'
        'The catalog and toolchain source lock are included; system apt packages can still change. Use the recorded image ID/archive for exact environment parity.\n'
        'Timing varies with hardware and load even with the same image. This package is not a proof of timing equivalence.\n'
        'SHA256SUMS detects accidental file changes; it is not a digital signature.\n')
    hashes=[f"{hashlib.sha256(archive.read(name)).hexdigest()}  {name}" for name in archive.namelist() if not name.endswith('/')]
    archive.writestr('SHA256SUMS','\n'.join(hashes)+'\n')
