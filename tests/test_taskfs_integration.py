"""Real four-invocation helper gate; ordinary SDK tests remain unchanged."""
import hashlib
import json
import os
from pathlib import Path
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time
from uuid import uuid4

import pytest
from app.config import get_settings
from app.judge_catalog import TOOLS, runtime_profile_id
from app.sandbox import Sandbox, SandboxError
from app import taskfs_docker as dockerfs
from app.workspace_cleanup import workspace_labels

pytestmark = [pytest.mark.taskfs_integration,
              pytest.mark.skipif(os.environ.get('RUN_TASKFS_INTEGRATION_TESTS') != '1',
                                 reason='Explicit real helper integration gate required')]

PROGRAM = b'''import sys,time
from pathlib import Path
token=sys.stdin.read().strip()
Path('ready').write_text(token)
deadline=time.monotonic()+100
while not Path('release').exists():
 if time.monotonic()>deadline:raise RuntimeError('Synthetic root release timed out')
 time.sleep(.02)
print(token)
'''
ROOT_PROBE = '''import json,os,stat
from pathlib import Path
p=Path('/work/run/ready')
if not p.is_file():print(json.dumps({'ready':False}));raise SystemExit(0)
work,streams=Path('/work'),Path('/streams')
s=os.statvfs(work)
assert work.stat().st_dev==streams.stat().st_dev
assert s.f_blocks*s.f_frsize<=4*1024**3 and s.f_files<=65536
assert stat.S_IMODE(Path('/control').stat().st_mode)==0o700
assert Path('/control').stat().st_dev!=work.stat().st_dev
for path,size in [('/tmp',128*1024**2),('/dev/shm',64*1024**2)]:
 v=os.statvfs(path);assert v.f_blocks*v.f_frsize<=size and v.f_files==65536
mounts=Path('/proc/self/mountinfo').read_text()
print(json.dumps({'ready':True,'token':p.read_text(),'work_device':work.stat().st_dev,
 'streams_device':streams.stat().st_dev,'disk_bytes':s.f_blocks*s.f_frsize,
 'filesystem_inodes':s.f_files,'mountinfo':mounts}))
'''


def pinned_images():
    settings=get_settings()
    values={'runtime':settings.runner_image,'renderer':settings.render_image,
            'helper':settings.taskfs_helper_image}
    assert all(re.fullmatch(r'sha256:[a-f0-9]{64}',value) for value in values.values()), \
        'The helper integration gate requires three immutable image IDs'
    expected=os.environ.get('EDITOR_TASKFS_TEST_ENGINE_SHA','')
    actual=hashlib.sha256(Path(dockerfs.__file__).with_name('taskfs.py').read_bytes()).hexdigest()
    assert re.fullmatch(r'[a-f0-9]{64}',expected) and expected==actual
    assert dockerfs.resolve_helper_image(values['helper'])==values['helper']
    assert settings.execution_concurrency==4, 'Do not reduce the four-invocation execution gate'
    return values,actual


def wait_for_four(roots,deadline):
    while time.monotonic()<deadline:
        rows=[]
        for root in roots:
            receipts=list(root.glob('.taskfs-*.json'))
            if len(receipts)!=1:continue
            value=json.loads(receipts[0].read_text())
            if value['phase']!='mounted':continue
            actor=dockerfs.inspect('container',value['actor'])
            if actor is None or not actor.get('State',{}).get('Running'):continue
            dockerfs.labels_match(actor.get('Config',{}).get('Labels'),value['labels'])
            # Root observes actual SDK state; an absent ready file is never
            # accepted as evidence that four actor processes overlapped.
            observed=json.loads(dockerfs.docker('exec',value['actor'],'python3.13','-c',ROOT_PROBE))
            if not observed['ready']:continue
            assert observed['work_device']==value['ready']['loop_rdev']
            rows.append({'receipt':value,'observed':observed,
                         'control_volumes':[m['Name'] for m in actor['Mounts']
                                            if m['Type']=='volume' and m['Destination']=='/control']})
        if len(rows)==4:
            assert len({r['observed']['work_device'] for r in rows})==4
            assert len({r['receipt']['ready']['filesystem_uuid'] for r in rows})==4
            assert len({r['receipt']['pool_volume'] for r in rows})==1
            assert len({r['observed']['token'] for r in rows})==4
            return rows
        time.sleep(.05)
    raise AssertionError('Four actual independent helper actors did not overlap')


def release_actor(row):
    dockerfs.docker('exec',row['receipt']['actor'],'python3.13','-c',
                    "from pathlib import Path;Path('/work/run/release').touch(mode=0o600)")


def inspect_and_remove_empty_pool(pool,work_root,helper_image,owner):
    expected={'zoj.taskfs.pool':hashlib.sha256(str(work_root.resolve()).encode()).hexdigest()}
    item=dockerfs.inspect('volume',pool)
    assert item is not None and item['Driver']=='local' and not item.get('Options')
    dockerfs.labels_match(item.get('Labels'),expected)
    name='zoj-taskfs-gate-inspect-'+uuid4().hex
    labels={'zoj.cleanup.owner':owner}
    code="""import json
from pathlib import Path
root=Path('/state/.taskfs')
tasks=sorted(p.name for p in root.glob('task-*'))
markers=sorted(p.name for p in (root/'.workspace-registry').glob('*.json'))
assert not tasks and not markers,(tasks,markers)
print(json.dumps({'task_folders':tasks,'registry_markers':markers,'empty':True}))
"""
    try:
        output=dockerfs.docker('run','--rm','--pull','never','--name',name,'--network=none',
            '--read-only','--cap-drop=ALL','--security-opt=no-new-privileges',
            '--label','zoj.cleanup.owner='+owner,
            '--mount','type=volume,src='+pool+',dst=/state,readonly,volume-nocopy',
            helper_image,'python','-c',code)
        proof=json.loads(output)
    finally:
        dockerfs.remove_container(name,labels,helper_image)
    dockerfs.docker('volume','rm',pool)
    assert dockerfs.inspect('volume',pool) is None
    return proof


def execute_gate(tmp_path,monkeypatch,cancel_one):
    images,engine=pinned_images()
    settings=get_settings()
    work_root=tmp_path/'owned-work'
    monkeypatch.setattr(settings,'work_dir',work_root)
    owner='taskfs-gate-'+uuid4().hex
    proof={'schema':'editor-helper-four-invocation/v1','owner':owner,'images':images,
           'engine_sha256':engine,'cancel_one':cancel_one,'passed':False,
           'docker_controller_sha256':hashlib.sha256(Path(dockerfs.__file__).read_bytes()).hexdigest(),
           'limits':{'cpu_ms':2000,'memory_mb':128,'output_bytes':4096,'wall_seconds':120},
           'production_or_remote_mutations':False}
    events=[Event() for _ in range(4)]
    sandboxes=[];roots=[];futures=[];snapshots=[]
    pool=ThreadPoolExecutor(max_workers=4)
    try:
        for event in events:
            def check(event=event):
                if event.is_set():raise SandboxError('Synthetic helper cancellation')
            box=Sandbox(check)
            sandboxes.append(box);roots.append(box.root)
            assert box.resolve_image(settings.runner_image)==images['runtime']
            assert box.taskfs_metadata()['taskfs_helper_image_id']==images['helper']
        proof['workspace_roots']=[str(root) for root in roots]
        def invocation(index):
            box=sandboxes[index]
            try:
                folder=box.new_folder();(folder/'Main.py').write_bytes(PROGRAM)
                return box.execute(folder,[TOOLS['python311'],'Main.py'],
                    ('case-'+str(index)+'\n').encode(),cpu_ms=2000,memory_mb=128,
                    output_bytes=4096,wall_seconds=120,
                    language_profile_id=runtime_profile_id('python311'))
            finally:box.close()
        futures=[pool.submit(invocation,index) for index in range(4)]
        snapshots=wait_for_four(roots,time.monotonic()+90)
        proof['simultaneous_actual_actors']=4
        proof['snapshots']=snapshots
        by_token={row['observed']['token']:row for row in snapshots}
        if cancel_one:events[0].set()
        for index in range(4):
            if not (cancel_one and index==0):release_actor(by_token['case-'+str(index)])
        for index,future in enumerate(futures):
            if cancel_one and index==0:
                with pytest.raises(SandboxError,match='Synthetic helper cancellation'):
                    future.result(timeout=150)
            else:
                result=future.result(timeout=150)
                assert result['status']=='ok' and result['exit_code']==0,result
                assert result['output']==('case-'+str(index)+'\n').encode()
                assert result['cpu_ms'] is not None
        proof['results_and_cancellation_match']=True
    except BaseException as error:
        proof['failure']={'type':type(error).__name__,'message':str(error)[-2000:]}
        raise
    finally:
        try:
            # Every source wait is bounded. Cancellation also reaches trusted
            # preparation/communication before registry ownership is released.
            for event in events:event.set()
            pool.shutdown(wait=True,cancel_futures=True)
            for box in sandboxes:box.close()
            assert not list(work_root.rglob('.taskfs-*.json'))
            assert not list((work_root/'.workspace-registry').glob('*.json'))
            for root in roots:
                labels=workspace_labels(root)
                selectors=[part for k,v in labels.items() for part in ('--filter','label='+k+'='+v)]
                assert not dockerfs.docker('ps','-aq',*selectors)
                receipt_owner=hashlib.sha256(str(root.resolve()).encode()).hexdigest()
                assert not dockerfs.docker('volume','ls','-q','--filter','label=zoj.taskfs.owner='+receipt_owner)
            for row in snapshots:
                for volume in row['control_volumes']:assert dockerfs.inspect('volume',volume) is None
            pool_name='zoj-taskfs-pool-'+hashlib.sha256(str(work_root.resolve()).encode()).hexdigest()[:24]
            if dockerfs.inspect('volume',pool_name) is not None:
                proof['pool_cleanup']=inspect_and_remove_empty_pool(pool_name,work_root,images['helper'],owner)
            proof['no_orphan_receipts_containers_or_volumes']=True
        except BaseException as error:
            proof['cleanup_error']={'type':type(error).__name__,'message':str(error)[-2000:]}
            raise
        finally:
            proof['passed']=proof.get('results_and_cancellation_match',False) and proof.get('no_orphan_receipts_containers_or_volumes',False)
            output=Path(os.environ.get('EDITOR_TASKFS_TEST_OUTPUT_DIR',str(tmp_path)))
            output.mkdir(parents=True,exist_ok=True)
            (output/('helper-cancel-one.json' if cancel_one else 'helper-success-four.json')).write_text(json.dumps(proof,indent=2)+'\n')

    assert proof['passed']


def test_actual_four_helpers_have_independent_finite_arenas_and_clean_success(tmp_path,monkeypatch):
    execute_gate(tmp_path,monkeypatch,False)


def test_actual_cancel_one_helper_preserves_other_three_and_cleans_all(tmp_path,monkeypatch):
    execute_gate(tmp_path,monkeypatch,True)
