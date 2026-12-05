"""Ops-only Editor quiescence. Never migrate, start or resume a writer.

All plaintext reports/backups are private. The workflow exports only CMS.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import time
from uuid import uuid4

PROJECT = 'zoj-editor'
APIS = {'api', 'api-blue', 'api-green'}
WORKERS = {'worker', 'worker-blue', 'worker-green'}
HISTORY = {'revisions': ['problem_id', 'number'], 'jobs': ['id'], 'folder_package_exports': ['id']}
TERMINAL = {'jobs': {'completed','failed','cancelled'},
            'folder_package_exports': {'completed','partial','failed','cancelled'},
            'access_mail_outbox': {'queued','failed','cancelled'}}
ZERO_SQL = """BEGIN READ ONLY; SET LOCAL statement_timeout='5s';
SELECT json_build_object('read_only',current_setting('transaction_read_only'),
 'postmaster',pg_postmaster_start_time()::text,'database_size',pg_database_size(current_database()),
 'sha256_probe',encode(sha256(convert_to('zoj-history-probe','UTF8')),'hex'),
 'clients',(SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
   AND backend_type='client backend' AND pid<>pg_backend_pid()),
 'counts',json_build_object(
  'jobs',(SELECT coalesce(json_object_agg(status,n),'{}'::json)FROM(SELECT status,count(*)n FROM jobs GROUP BY status)s),
  'folder_package_exports',(SELECT coalesce(json_object_agg(status,n),'{}'::json)FROM(SELECT status,count(*)n FROM folder_package_exports GROUP BY status)s),
  'access_mail_outbox',(SELECT coalesce(json_object_agg(status,n),'{}'::json)FROM(SELECT status,count(*)n FROM access_mail_outbox GROUP BY status)s)));
ROLLBACK;"""
PSQL = 'exec psql -X -qAt -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB"'


class OpsError(RuntimeError):
    pass


def require(value, code):
    if not value:
        raise OpsError(code)


def sha(body):
    return hashlib.sha256(body).hexdigest()


def topology_hash(rows):
    fields = ('id','image_id','image_ref','service','project','running')
    values = [{k:r[k] for k in fields} for r in rows]
    return sha(json.dumps(sorted(values,key=lambda r:r['id']),sort_keys=True,separators=(',',':')).encode())


def zero(value, *, no_clients=False):
    require(value['read_only']=='on','database_not_read_only')
    require(set(value['counts'])==set(TERMINAL),'unknown_queue_scope')
    for table,counts in value['counts'].items():
        require(all(type(n)is int and n>=0 for n in counts.values()),'invalid_queue_counts')
        require(all(n==0 or status in TERMINAL[table] for status,n in counts.items()),'work_not_zero')
    if no_clients:
        require(value['clients']==0,'old_database_client_remains')


def validate_plan(plan,phase):
    require(plan.get('schema')=='zoj-editor-catalog-quiesce/v1','unknown_ops_plan')
    require(plan.get('approved_phase')==phase,'ops_phase_not_approved')
    poll=plan.get('post_stop_poll_seconds')
    require(type(poll)is int and 1<=poll<=60,'invalid_post_stop_poll_seconds')
    if phase=='inspect':
        require(plan.get('mutations_approved')is False,'inspect_mutations_must_be_disabled')
    else:
        require(plan.get('mutations_approved')is True and bool(plan.get('root_go_reference'))
                and re.fullmatch('[0-9a-f]{32}',plan.get('operation_nonce')or '')
                and re.fullmatch('[0-9a-f]{32}',plan.get('verified_ingress_nonce')or '')
                and re.fullmatch('[0-9a-f]{64}',plan.get('verified_ingress_proof_sha256')or ''),
                'operational_go_missing')


def private_write(path,body):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'wb')as f:
        f.write(body);f.flush();os.fsync(f.fileno())


def private_stream(path):
    return os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'wb')


def reap_cli(proc):
    if proc.poll()is None:
        proc.terminate()
        try:proc.wait(timeout=5)
        except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=5)


def sync_dir(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)


def safe_file(path):
    s=path.lstat()
    require(stat.S_ISREG(s.st_mode)and s.st_uid==os.getuid()and s.st_nlink==1,'unsafe_private_source')
    require(not s.st_mode&0o022,'writable_private_source')
    require(s.st_size<=2*1024**2,'oversized_private_source')
    return path.read_bytes()


def quiesce(io,plan):
    """Failure intentionally retains every stop/drain and the deployment hold."""
    io.verify_preimage(plan)
    io.backup_runtime()
    io.stable_zero(no_clients=False)
    io.create_hold()
    io.journal('drain-worker-intent')
    io.signal_worker()
    io.wait_worker_idle()
    io.stable_zero(no_clients=False)
    io.assert_cas()
    io.journal('stop-old-api-writers-intent')
    io.stop_apis()
    io.stable_zero(no_clients=False)
    io.wait_worker_idle()
    io.assert_cas()
    io.journal('stop-drained-worker-intent')
    io.stop_worker()
    io.assert_all_stopped()
    io.stable_zero(no_clients=True)
    io.journal('backup-original-history-intent')
    io.backup_database()
    io.assert_all_stopped()
    io.stable_zero(no_clients=True)
    io.journal('quiesced-awaiting-explicit-root-handoff')


class PgSession:
    """One exported READ ONLY snapshot for pg_dump and original-column hashes."""
    def __init__(self,io):
        self.io=io;self.error=private_stream(io.backup/'snapshot.stderr')
        self.proc=subprocess.Popen(['docker','exec','-i',io.db,'sh','-ec',PSQL],
             stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=self.error,bufsize=0)
        self.buffer=b''
    def lines(self,sql,timeout=300):
        marker='__ZOJ_'+uuid4().hex
        self.proc.stdin.write((sql+'\n\\echo '+marker+'\n').encode());self.proc.stdin.flush()
        deadline=time.monotonic()+timeout
        while True:
            if b'\n'not in self.buffer:
                remain=deadline-time.monotonic();require(remain>0,'snapshot_query_timeout')
                require(select.select([self.proc.stdout],[],[],remain)[0],'snapshot_query_timeout')
                data=os.read(self.proc.stdout.fileno(),65536)
                require(data,'snapshot_query_failed');self.buffer+=data
                require(len(self.buffer)<1024**2,'unexpected_snapshot_protocol_size')
                continue
            line,self.buffer=self.buffer.split(b'\n',1);text=line.decode('utf-8')
            if text==marker:return
            if text:yield text
    def one(self,sql):
        values=list(self.lines(sql));require(len(values)==1,'unexpected_snapshot_response')
        return json.loads(values[0])
    def close(self):
        try:
            if self.proc.poll()is None:
                self.proc.stdin.write(b'ROLLBACK;\n');self.proc.stdin.close()
                require(self.proc.wait(timeout=10)==0,'snapshot_close_failed')
        finally:
            reap_cli(self.proc)
            self.error.close()


class LiveIO:
    def __init__(self,root,plan,report):
        self.root=root;self.plan=plan;self.report=report;self.backup=None;self.saved={};self.hold_created=False
    def run(self,args,stdin=None,timeout=40):
        p=subprocess.run(args,input=stdin,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
        require(p.returncode==0,'private_operation_failed')
        return p.stdout
    def docker(self,*args,**kwargs):return self.run(['docker',*args],**kwargs)
    def inventory(self):
        ids=self.docker('ps','-aq','--filter','label=com.docker.compose.project='+PROJECT).split();rows=[];db=[]
        for identifier in ids:
            require(re.fullmatch('[a-f0-9]{12,64}',identifier),'invalid_container_id')
            c=json.loads(self.docker('inspect',identifier))[0];labels=c['Config']['Labels']
            require(labels.get('com.docker.compose.project')==PROJECT,'project_identity_changed')
            service=labels.get('com.docker.compose.service')
            item={'id':c['Id'],'image_id':c['Image'],'image_ref':c['Config']['Image'],'service':service,'project':PROJECT,'running':c['State']['Running']}
            if service in APIS|WORKERS:rows.append(item)
            if service=='db'and item['running']:db.append(item)
        require(len(db)==1,'database_identity_ambiguous')
        self.db=db[0]['id'];return rows,db[0]
    @contextmanager
    def lock(self):
        path=self.root/'config/deploy.lock';safe_file(path)
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW);deadline=time.monotonic()+600
        try:
            while True:
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);break
                except BlockingIOError:
                    require(time.monotonic()<deadline,'deployment_lock_busy');time.sleep(.25)
            yield
        finally:os.close(fd)
    def pg_counts(self):
        text=self.docker('exec','-i',self.db,'sh','-ec',PSQL,stdin=ZERO_SQL,timeout=20)
        values=[json.loads(line)for line in text.splitlines()if line.strip()]
        require(len(values)==1,'unexpected_database_counts')
        return values[0]
    def verify_preimage(self,plan):
        rows,db=self.inventory();require(topology_hash(rows)==plan['expected_topology_sha256'],'approved_runtime_preimage_changed')
        active=[r for r in rows if r['running']];apis=[r for r in active if r['service']in APIS];workers=[r for r in active if r['service']in WORKERS]
        require({r['service']for r in apis}==APIS and len(apis)==3 and len(workers)==1,'old_writer_scope_changed')
        require(len({r['service']for r in rows})==len(rows),'duplicate_service_container')
        self.rows=rows;self.active=active;self.apis=apis;self.worker=workers[0];self.db_row=db
        require(not(self.root/'config/recovery-required').exists(),'existing_deployment_recovery_hold')
        for name in ['editor.env','release.env']:
            path=self.root/'config'/name;self.saved[str(path)]=sha(safe_file(path))
        counts=self.pg_counts();zero(counts)
        require(counts.get('sha256_probe')==sha(b'zoj-history-probe'),'server_history_hash_unavailable')
        self.postmaster=counts['postmaster'];size=counts['database_size'];self.dump_limit=2*size+64*1024**2
        require(self.dump_limit<=16*1024**3,'backup_requires_capacity_review')
        dimensions=os.statvfs(self.root/'backups')
        require(dimensions.f_bavail*dimensions.f_frsize>=self.dump_limit+2*1024**3,'backup_headroom_unavailable')
        self.report.update(preimage_sha256=topology_hash(rows),containers=rows,database=db,database_preflight=counts,config_preimage_sha256=dict(self.saved))
    def journal(self,phase):
        self.report['phase']=phase;self.report['sampled_at']=datetime.now(timezone.utc).isoformat()
        if self.backup:
            temp=self.backup/('state-'+uuid4().hex+'.tmp');private_write(temp,(json.dumps(self.report,sort_keys=True)+'\n').encode());os.replace(temp,self.backup/'state.private.json');sync_dir(self.backup)
    def backup_runtime(self):
        nonce=self.plan['operation_nonce'];require(re.fullmatch('[a-f0-9]{32}',nonce or ''),'root_operation_nonce_missing')
        target=self.root/'backups'/('catalog-quiesce-'+nonce);target.mkdir(mode=0o700,exist_ok=False)
        self.backup=target;sync_dir(self.backup.parent)
        for path in self.saved:
            private_write(self.backup/Path(path).name,safe_file(Path(path)))
        full=[json.loads(self.docker('inspect',r['id']))[0]for r in [*self.rows,self.db_row]]
        private_write(self.backup/'containers.private.json',json.dumps(full).encode())
        self.report['backup_directory']=str(self.backup);self.journal('private-preimage-backed-up')
    def assert_cas(self):
        for path,digest in self.saved.items():require(sha(safe_file(Path(path)))==digest,'deployment_config_preimage_changed')
        rows,db=self.inventory();require(db==self.db_row,'database_container_changed')
        original={r['id']:{k:v for k,v in r.items()if k!='running'}for r in self.rows}
        current={r['id']:{k:v for k,v in r.items()if k!='running'}for r in rows}
        require(current==original,'writer_identity_or_image_changed')
    def stable_zero(self,*,no_clients):
        for turn in range(2):
            self.assert_cas();value=self.pg_counts()
            self.report.setdefault('zero_observations',[]).append(value)
            zero(value,no_clients=no_clients)
            require(value['postmaster']==self.postmaster,'database_restarted')
            if turn==0:time.sleep(self.plan['post_stop_poll_seconds'])
    def create_hold(self):
        self.assert_cas();body=json.dumps({'operation':'catalog-quiesce','nonce':self.plan['operation_nonce'],'backup_directory':str(self.backup),'requires_explicit_root_handoff':True}).encode()+b'\n'
        private_write(self.root/'config/recovery-required',body);sync_dir(self.root/'config');self.hold_created=True
        self.report['owned_hold_sha256']=sha(body)
        self.report.update(hold_retained=True,automatic_writer_resume=False)
    def signal_worker(self):self.assert_cas();self.docker('kill','--signal=USR1',self.worker['id'])
    def wait_worker_idle(self):
        deadline=time.monotonic()+600
        script="import time;from pathlib import Path; p=Path('/tmp/editor-worker-ready'); assert p.is_file()and time.time()-p.stat().st_mtime<60 and Path('/tmp/editor-worker-drained').is_file()"
        while True:
            self.assert_cas()
            p=subprocess.run(['docker','exec',self.worker['id'],'python','-c',script],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
            if p.returncode==0:return
            require(time.monotonic()<deadline,'worker_drain_timeout');time.sleep(.5)
    def stop(self,rows):
        self.assert_cas();processes=[]
        try:
            for row in rows:
                require(row['id']in {r['id']for r in self.active},'unapproved_stop_target')
                processes.append(subprocess.Popen(['docker','stop','--time','-1',row['id']],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL))
            deadline=time.monotonic()+600
            while any(p.poll()is None for p in processes):
                require(time.monotonic()<deadline,'graceful_stop_timeout');time.sleep(.25)
            require(all(p.returncode==0 for p in processes),'graceful_stop_failed')
        finally:
            # Terminate only the waiting Docker CLI on failure. Never force-kill,
            # recreate or resume an application container.
            for p in processes:
                reap_cli(p)
    def stop_apis(self):self.stop(self.apis)
    def stop_worker(self):self.stop([self.worker])
    def assert_all_stopped(self):
        self.assert_cas();rows,_=self.inventory();require(not any(r['running']for r in rows),'old_writer_still_running')
    def backup_database(self):
        session=PgSession(self)
        try:
            snapshot=session.one("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL statement_timeout='5min'; SET LOCAL TIME ZONE 'UTC'; SET LOCAL DateStyle='ISO, YMD'; SELECT json_build_object('snapshot',pg_export_snapshot(),'read_only',current_setting('transaction_read_only'),'probe',encode(sha256(convert_to('zoj-history-probe','UTF8')),'hex'));" )
            require(snapshot['read_only']=='on'and snapshot['probe']==sha(b'zoj-history-probe')and re.fullmatch('[0-9A-Fa-f-]+',snapshot['snapshot']),'invalid_exported_snapshot')
            target=self.backup/'postgres-original.dump';error=self.backup/'pg-dump.stderr'
            args=['docker','exec',self.db,'sh','-ec','exec pg_dump --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --format=custom --snapshot="$1"','pg-dump',snapshot['snapshot']]
            fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'wb')as out,private_stream(error)as err:
                proc=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=err);size=0;digest=hashlib.sha256();deadline=time.monotonic()+900
                try:
                    while True:
                        require(time.monotonic()<deadline,'pg_dump_timeout')
                        require(select.select([proc.stdout],[],[],min(30,max(.1,deadline-time.monotonic())))[0],'pg_dump_stalled')
                        chunk=os.read(proc.stdout.fileno(),1024**2)
                        if not chunk:break
                        size+=len(chunk);require(size<=self.dump_limit,'pg_dump_capacity_limit')
                        free=os.statvfs(self.backup);require(free.f_bavail*free.f_frsize>=len(chunk)+2*1024**3,'backup_recovery_headroom_exhausted')
                        out.write(chunk);digest.update(chunk)
                    require(proc.wait(timeout=10)==0,'pg_dump_failed');out.flush();os.fsync(out.fileno())
                finally:
                    reap_cli(proc)
            with target.open('rb')as dump:require(dump.read(5)==b'PGDMP','custom_dump_header_missing')
            with target.open('rb')as dump,private_stream(self.backup/'pg-restore-list.private.txt')as toc,private_stream(self.backup/'pg-restore.stderr')as err:
                checked=subprocess.run(['docker','exec','-i',self.db,'pg_restore','--list'],stdin=dump,stdout=toc,stderr=err,timeout=300)
                require(checked.returncode==0,'custom_dump_toc_invalid')
            manifest={'snapshot':snapshot['snapshot'],'algorithm':'PostgreSQL sha256(convert_to(row_to_json(original-column-row)::text,UTF8)); UTC/ISO','tables':{},'blobs_files_read':False}
            for table,keys in HISTORY.items():
                columns=session.one("SELECT json_agg(column_name ORDER BY ordinal_position)FROM information_schema.columns WHERE table_schema='public'AND table_name='"+table+"';")
                require(columns and set(keys)<=set(columns),'historical_columns_missing')
                query="SELECT json_build_object('key',json_build_array("+','.join(keys)+"),'sha256',encode(sha256(convert_to(row_to_json(t)::text,'UTF8')),'hex'))FROM public."+table+' t ORDER BY '+','.join(keys)+';'
                file=self.backup/(table+'.original-rows.jsonl');count=0;streamhash=hashlib.sha256();fd=os.open(file,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                with os.fdopen(fd,'wb')as out:
                    for line in session.lines(query):
                        item=json.loads(line);require(set(item)=={'key','sha256'}and re.fullmatch('[0-9a-f]{64}',item['sha256']),'invalid_historical_hash_row')
                        body=(line+'\n').encode();free=os.statvfs(self.backup)
                        require(free.f_bavail*free.f_frsize>=len(body)+2*1024**3,'backup_recovery_headroom_exhausted')
                        out.write(body);streamhash.update(body);count+=1
                    out.flush();os.fsync(out.fileno())
                manifest['tables'][table]={'original_columns':columns,'primary_key':keys,'rows':count,'path':str(file),'sha256':streamhash.hexdigest()}
            private_write(self.backup/'original-history-manifest.private.json',(json.dumps(manifest,sort_keys=True)+'\n').encode());sync_dir(self.backup)
            self.report['database_backup']={'snapshot':snapshot['snapshot'],'path':str(target),'bytes':size,'sha256':digest.hexdigest(),'toc_verified':True,'original_history_manifest':str(self.backup/'original-history-manifest.private.json'),'original_history_manifest_sha256':sha((self.backup/'original-history-manifest.private.json').read_bytes()),'tables':{t:{'rows':v['rows'],'sha256':v['sha256']}for t,v in manifest['tables'].items()},'blobs_files_read':False}
        except BaseException:
            try:session.close()
            except Exception as cleanup:self.report['snapshot_cleanup_error_type']=type(cleanup).__name__
            raise
        else:session.close()


def main():
    p=argparse.ArgumentParser();p.add_argument('--plan',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--phase',choices=['inspect','quiesce'],default='inspect');a=p.parse_args()
    temp=Path(os.environ['RUNNER_TEMP']).resolve(strict=True);parent=a.output.parent.resolve(strict=True)
    require(parent!=temp and parent.is_relative_to(temp)and not parent.stat().st_mode&0o077,'private_runner_report_required')
    os.umask(0o077)
    report={'passed':False,'phase':a.phase,'read_only':a.phase=='inspect','automatic_writer_resume':False,
            'scope':'Editor old writers only; Core/Contest/Problems/global late-writer checks remain separate',
            'ops_source_sha256':sha(Path(__file__).read_bytes()),'source_commit':os.environ.get('GITHUB_SHA'),
            'application_or_database_mutation':False,'blob_files_scanned':False}
    io=None
    try:
        plan=json.loads(a.plan.read_bytes());validate_plan(plan,a.phase)
        root=Path(plan['deployment_root']).resolve(strict=True);require(root==Path('/srv/zoj-editor'),'unexpected_deployment_root')
        io=LiveIO(root,plan,report)
        with io.lock():
            if a.phase=='quiesce':
                quiesce(io,plan)
            else:io.verify_preimage(plan);report.update(read_only=True,phase='inspect-only-no-signals-no-stop')
            report['passed']=True
    except Exception as error:
        report['passed']=False;report['error_type']=type(error).__name__
        if isinstance(error,OpsError)and re.fullmatch('[a-z_]+',str(error)):report['error_code']=str(error)
        if io and io.backup:io.journal('failed-no-automatic-writer-resume')
    private_write(a.output,(json.dumps(report,sort_keys=True)+'\n').encode())
    return 0 if report['passed']else 1


if __name__=='__main__':raise SystemExit(main())
