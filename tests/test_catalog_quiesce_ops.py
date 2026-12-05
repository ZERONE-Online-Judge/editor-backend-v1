"""Pure source/runtime-model tests. No SSH, Docker, PG or deployment mutation."""
import copy
import importlib.util
import json
from pathlib import Path
import stat

import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('catalog_quiesce_ops',ROOT/'deploy/ops/catalog_quiesce.py')
ops=importlib.util.module_from_spec(spec);spec.loader.exec_module(ops)


def counts(**changes):
 value={'read_only':'on','postmaster':'frozen','database_size':1024,'clients':0,
  'counts':{'jobs':{'completed':7},'folder_package_exports':{'partial':1},'access_mail_outbox':{'queued':2}}}
 value.update(changes);return value


def test_queued_work_is_not_confused_with_terminal_partial_exports_or_external_mail():
 ops.zero(counts(),no_clients=True)
 value=counts();value['counts']['jobs']['queued']=1
 with pytest.raises(ops.OpsError,match='work_not_zero'):ops.zero(value)
 value=counts();value['counts']['access_mail_outbox']['sending']=1
 with pytest.raises(ops.OpsError,match='work_not_zero'):ops.zero(value)


def test_post_stop_requires_no_old_pg_connections():
 with pytest.raises(ops.OpsError,match='client_remains'):ops.zero(counts(clients=1),no_clients=True)


def test_pg_read_only_and_unknown_status_fail_closed():
 with pytest.raises(ops.OpsError,match='not_read_only'):ops.zero(counts(read_only='off'))
 value=counts();value['counts']['jobs']['unrecognized']=1
 with pytest.raises(ops.OpsError,match='work_not_zero'):ops.zero(value)


class Model:
 def __init__(self,fail=None):self.events=[];self.fail=fail;self.hold=False
 def step(self,name):
  self.events.append(name)
  if self.fail==name:raise ops.OpsError(name)
 def verify_preimage(self,plan):self.step('preimage')
 def backup_runtime(self):self.step('runtime-backup')
 def stable_zero(self,*,no_clients):self.step('zero-clients'if no_clients else'zero')
 def create_hold(self):self.hold=True;self.step('hold')
 def journal(self,phase):self.step(phase)
 def signal_worker(self):self.step('USR1')
 def wait_worker_idle(self):self.step('worker-idle')
 def assert_cas(self):self.step('CAS')
 def stop_apis(self):self.step('stop-api3')
 def stop_worker(self):self.step('stop-worker')
 def assert_all_stopped(self):self.step('all-stopped')
 def backup_database(self):self.step('PG-snapshot-dump-history')


def test_quiesce_orders_pg_zero_drain_api_stop_worker_stop_then_same_snapshot_backup():
 io=Model();ops.quiesce(io,{})
 assert io.hold
 assert io.events.index('runtime-backup')<io.events.index('USR1')
 assert io.events.index('zero')<io.events.index('USR1')<io.events.index('worker-idle')<io.events.index('stop-api3')<io.events.index('stop-worker')
 assert io.events.index('stop-worker')<io.events.index('zero-clients')<io.events.index('PG-snapshot-dump-history')
 assert io.events[-1]=='quiesced-awaiting-explicit-root-handoff'


@pytest.mark.parametrize('failure',['worker-idle','stop-api3','stop-worker','PG-snapshot-dump-history'])
def test_failure_retains_hold_and_never_automatically_resumes_writers(failure):
 io=Model(failure)
 with pytest.raises(ops.OpsError):ops.quiesce(io,{})
 assert io.hold and not any('resume'in x or 'USR2'in x or 'start-container'in x for x in io.events)
 assert 'quiesced-awaiting-explicit-root-handoff'not in io.events


def test_preimage_failure_has_no_mutating_signal_or_hold():
 io=Model('preimage')
 with pytest.raises(ops.OpsError):ops.quiesce(io,{})
 assert io.events==['preimage']and not io.hold


def test_topology_cas_binds_full_ids_images_and_running_state():
 rows=[{'id':'a'*64,'image_id':'sha256:'+'b'*64,'image_ref':'old:release','service':'api','project':'zoj-editor','running':True}]
 original=ops.topology_hash(rows)
 for key,value in [('id','c'*64),('image_id','sha256:'+'d'*64),('running',False)]:
  changed=copy.deepcopy(rows);changed[0][key]=value;assert ops.topology_hash(changed)!=original
 assert ops.topology_hash(rows)==ops.topology_hash(list(reversed(rows)))


def test_private_backup_files_are_exclusive0600_even_with_permissive_umask(tmp_path):
 path=tmp_path/'secret';ops.private_write(path,b'private')
 assert stat.S_IMODE(path.stat().st_mode)==0o600
 with pytest.raises(FileExistsError):ops.private_write(path,b'overwrite')
 stream=tmp_path/'error'
 with ops.private_stream(stream)as file:file.write(b'private error')
 assert stat.S_IMODE(stream.stat().st_mode)==0o600


def test_default_plan_and_workflow_cannot_quiesce_on_push():
 plan=json.loads((ROOT/'deploy/ops/catalog-quiesce-plan.json').read_bytes())
 assert plan['approved_phase']=='inspect'and plan['mutations_approved']is False
 assert plan['operation_nonce']is None and plan['verified_ingress_nonce']is None
 text=(ROOT/'.github/workflows/catalog-quiesce.yml').read_text()
 assert 'editor-backend-production'in text and 'persist-credentials: false'in text
 assert '--phase "$phase"'in text and 'openssl cms -encrypt'in text
 assert 'path: ${{ runner.temp }}'in text and '/quiesce.cms'in text
 assert 'path: ${{ runner.temp }}/zoj-editor-quiesce-${{ github.run_id }}-${{ github.run_attempt }}/report.json'not in text
 assert not any(x in text for x in ['sudo ','docker start','docker compose up','SIGUSR2'])


def test_pg_snapshot_and_original_composite_revision_key_are_explicit():
 text=(ROOT/'deploy/ops/catalog_quiesce.py').read_text()
 assert ops.HISTORY['revisions']==['problem_id','number']
 assert 'ISOLATION LEVEL REPEATABLE READ READ ONLY'in text
 assert 'pg_export_snapshot()'in text and '--snapshot="$1"'in text
 assert 'row_to_json(t)::text'in text and "'original_columns':columns"in text
 assert 'pg_restore' in text and "'--time','-1'"in text
 assert '--no-acl'not in text and '--no-owner'not in text
 assert 'blobs_files_read' in text


def test_export_snapshot_protocol_streams_with_bounded_lines_and_reaps(tmp_path):
 import subprocess,sys
 session=ops.PgSession.__new__(ops.PgSession)
 session.error=ops.private_stream(tmp_path/'stderr')
 source="""import sys,json
for line in sys.stdin:
 if line.startswith('\\\\echo '):
  print(json.dumps({'read_only':'on','snapshot':'00000001-00000002-1'}))
  print(line.split()[1],flush=True)
 elif line.strip()=='ROLLBACK;':break
"""
 session.proc=subprocess.Popen([sys.executable,'-u','-c',source],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=session.error,bufsize=0)
 session.buffer=b''
 try:
  assert session.one('SELECT synthetic_protocol_only;')['read_only']=='on'
 finally:session.close()
 assert session.proc.poll()==0


def test_replayed_backup_nonce_cannot_modify_existing_operation_journal(tmp_path):
 nonce='a'*32;folder=tmp_path/'backups'/('catalog-quiesce-'+nonce);folder.mkdir(parents=True)
 sentinel=folder/'state.private.json';sentinel.write_bytes(b'original immutable journal')
 io=ops.LiveIO(tmp_path,{'operation_nonce':nonce},{})
 with pytest.raises(FileExistsError):io.backup_runtime()
 assert io.backup is None and sentinel.read_bytes()==b'original immutable journal'


def approved_plan(phase='inspect'):
 plan=json.loads((ROOT/'deploy/ops/catalog-quiesce-plan.json').read_bytes())
 if phase=='quiesce':
  plan.update(approved_phase=phase,mutations_approved=True,root_go_reference='root-reviewed-go',
   operation_nonce='a'*32,verified_ingress_nonce='b'*32,verified_ingress_proof_sha256='c'*64)
 return plan


def test_cli_phase_must_equal_explicit_plan_phase_before_any_io():
 for phase,other in [('inspect','quiesce'),('quiesce','inspect')]:
  with pytest.raises(ops.OpsError,match='ops_phase_not_approved'):
   ops.validate_plan(approved_plan(other),phase)
 ops.validate_plan(approved_plan(),'inspect')
 ops.validate_plan(approved_plan('quiesce'),'quiesce')


@pytest.mark.parametrize('value',[None,True,False,0,-1,61,1.0,'5'])
def test_poll_interval_rejects_missing_bool_and_out_of_range_values(value):
 plan=approved_plan();plan['post_stop_poll_seconds']=value
 with pytest.raises(ops.OpsError,match='invalid_post_stop_poll_seconds'):
  ops.validate_plan(plan,'inspect')


def test_poll_interval_accepts_only_bounded_integer_endpoints():
 for value in (1,60):
  plan=approved_plan();plan['post_stop_poll_seconds']=value;ops.validate_plan(plan,'inspect')


@pytest.mark.parametrize('value',[None,'','a'*63,'a'*65,'g'*64,'A'*64])
def test_quiesce_requires_exact_reviewed_ingress_proof_sha(value):
 plan=approved_plan('quiesce');plan['verified_ingress_proof_sha256']=value
 with pytest.raises(ops.OpsError,match='operational_go_missing'):
  ops.validate_plan(plan,'quiesce')


def test_inspect_refuses_mutation_approval_even_with_valid_quiesce_authority():
 plan=approved_plan('quiesce');plan['approved_phase']='inspect'
 with pytest.raises(ops.OpsError,match='inspect_mutations_must_be_disabled'):
  ops.validate_plan(plan,'inspect')
