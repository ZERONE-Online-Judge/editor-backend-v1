"""Release one verified Editor quiescence hold. Never start a writer or mutate PG."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

import catalog_quiesce as ops

HEX64=re.compile('[0-9a-f]{64}')
HEX40=re.compile('[0-9a-f]{40}')
HEX32=re.compile('[0-9a-f]{32}')
TERMINAL_PHASE='quiesced-awaiting-explicit-root-handoff'


def validate_plan(plan,phase):
    ops.require(plan.get('schema')=='zoj-editor-catalog-handoff/v1','unknown_handoff_plan')
    ops.require(plan.get('approved_phase')==phase,'handoff_phase_not_approved')
    poll=plan.get('post_stop_poll_seconds')
    ops.require(type(poll)is int and 1<=poll<=60,'invalid_post_stop_poll_seconds')
    if phase=='inspect':
        ops.require(plan.get('mutations_approved')is False and plan.get('release_approved')is False,
                    'inspect_mutations_must_be_disabled')
    else:
        ops.require(plan.get('mutations_approved')is True and plan.get('release_approved')is True
                    and bool(plan.get('root_go_reference')),'handoff_go_missing')
    for key in ['root_proof_sha256','expected_hold_sha256','expected_quiesced_journal_sha256',
                'expected_history_manifest_sha256','expected_backup_sha256',
                'expected_database_identity_sha256','expected_old_stopped_topology_sha256']:
        ops.require(isinstance(plan.get(key),str)and HEX64.fullmatch(plan[key]),'invalid_handoff_proof')
    ops.require(isinstance(plan.get('target_main_sha'),str)and HEX40.fullmatch(plan['target_main_sha']),
                'invalid_target_main_sha')
    ops.require(plan.get('target_backend_main_sha')==plan['target_main_sha'],'target_backend_main_sha_differs')
    ops.require(type(plan.get('expected_backup_bytes'))is int and 5<=plan['expected_backup_bytes']<=16*1024**3,
                'invalid_backup_size')
    configs=plan.get('expected_original_config_sha256',{})
    ops.require(set(configs)=={'editor.env','release.env'}and all(isinstance(v,str)and HEX64.fullmatch(v)for v in configs.values()),'invalid_original_config_proof')
    tables=plan.get('expected_history_tables',{})
    ops.require(set(tables)==set(ops.HISTORY)and all(type(v.get('rows'))is int and v['rows']>=0
                and isinstance(v.get('sha256'),str)and HEX64.fullmatch(v['sha256'])for v in tables.values()),'invalid_history_table_proof')
    ops.require(isinstance(plan.get('operation_nonce'),str)and HEX32.fullmatch(plan['operation_nonce']),
                'invalid_operation_nonce')


def file_identity(path,max_bytes=None):
    s=path.lstat()
    ops.require(stat.S_ISREG(s.st_mode)and s.st_uid==os.getuid()and s.st_nlink==1
                and stat.S_IMODE(s.st_mode)==0o600,'unsafe_handoff_private_file')
    if max_bytes is not None:ops.require(s.st_size<=max_bytes,'oversized_handoff_file')
    return s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns


def file_hash(path,max_bytes,*,header=None):
    before=file_identity(path,max_bytes);fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    digest=hashlib.sha256();size=0;deadline=time.monotonic()+900
    with os.fdopen(fd,'rb')as f:
        s=os.fstat(f.fileno());ops.require((s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)==before,
                                        'handoff_file_changed')
        while True:
            ops.require(time.monotonic()<deadline,'handoff_hash_timeout')
            block=f.read(1024**2)
            if not block:break
            if size==0 and header is not None:ops.require(block.startswith(header),'custom_dump_header_missing')
            size+=len(block);ops.require(size<=max_bytes,'oversized_handoff_file');digest.update(block)
    ops.require(file_identity(path,max_bytes)==before,'handoff_file_changed')
    if header is not None:ops.require(size>=len(header),'custom_dump_header_missing')
    return digest.hexdigest(),size


def private_json(path,expected_sha):
    file_identity(path,2*1024**2);raw=ops.safe_file(path)
    ops.require(ops.sha(raw)==expected_sha,'handoff_preimage_hash_changed')
    return json.loads(raw)


def verify_persistent_evidence(root,plan):
    """All expected paths are derived from one approved nonce, never a manifest path."""
    nonce=plan['operation_nonce'];folder=root/'backups'/('catalog-quiesce-'+nonce)
    st=folder.lstat()
    ops.require(stat.S_ISDIR(st.st_mode)and st.st_uid==os.getuid()
                and stat.S_IMODE(st.st_mode)==0o700 and folder.resolve(strict=True)==folder,
                'unsafe_quiescence_backup_folder')
    holdpath=root/'config/recovery-required'
    hold_identity=file_identity(holdpath,2*1024**2)
    hold=private_json(holdpath,plan['expected_hold_sha256'])
    ops.require(hold=={'operation':'catalog-quiesce','nonce':nonce,'backup_directory':str(folder),
                       'requires_explicit_root_handoff':True},'unowned_recovery_hold')
    state=private_json(folder/'state.private.json',plan['expected_quiesced_journal_sha256'])
    ops.require(state.get('phase')==TERMINAL_PHASE and state.get('backup_directory')==str(folder)
                and state.get('automatic_writer_resume')is False
                and state.get('application_or_database_mutation')is False
                and not state.get('snapshot_cleanup_error_type'),'quiescence_not_complete')
    # The final persisted phase precedes main() setting the report's passed=True.
    # Its exact approved hash + terminal phase are authoritative here, not that placeholder.
    ops.require(identity_sha(state['database'])==plan['expected_database_identity_sha256'],'approved_database_identity_changed')
    frozen_stopped=[{**row,'running':False}for row in state['containers']]
    ops.require(ops.topology_hash(frozen_stopped)==plan['expected_old_stopped_topology_sha256'],'approved_old_topology_changed')
    ops.require({Path(k).name:v for k,v in state['config_preimage_sha256'].items()}==plan['expected_original_config_sha256'],'approved_config_hashes_changed')
    backup=state['database_backup']
    ops.require(backup['toc_verified']is True and backup['blobs_files_read']is False
                and backup['original_history_manifest']==str(folder/'original-history-manifest.private.json')
                and backup['original_history_manifest_sha256']==plan['expected_history_manifest_sha256'],
                'backup_manifest_identity_changed')
    ops.require(backup['sha256']==plan['expected_backup_sha256']and backup['bytes']==plan['expected_backup_bytes']
                and backup['tables']==plan['expected_history_tables'],'approved_backup_evidence_changed')
    manifest=private_json(folder/'original-history-manifest.private.json',plan['expected_history_manifest_sha256'])
    ops.require(manifest['snapshot']==backup['snapshot']and manifest['blobs_files_read']is False
                and set(manifest['tables'])==set(ops.HISTORY),'historical_manifest_scope_changed')
    files={}
    for name,keys in ops.HISTORY.items():
        row=manifest['tables'][name];path=folder/(name+'.original-rows.jsonl')
        ops.require(row['path']==str(path)and row['primary_key']==keys
                    and type(row['rows'])is int and row['rows']>=0
                    and isinstance(row['original_columns'],list)and set(keys)<=set(row['original_columns']),
                    'historical_manifest_columns_changed')
        digest,size=file_hash(path,16*1024**3)
        ops.require(digest==row['sha256']and backup['tables'][name]=={'rows':row['rows'],'sha256':digest},
                    'historical_row_backup_changed')
        # Validate the original emitted row count without holding rows/PII in memory.
        count=0
        with path.open('rb')as stream:
            while True:
                line=stream.readline(1024**2+1)
                if not line:break
                ops.require(len(line)<=1024**2,'historical_hash_row_too_large')
                value=json.loads(line)
                ops.require(set(value)=={'key','sha256'}and isinstance(value['key'],list)
                            and len(value['key'])==len(keys)and isinstance(value['sha256'],str)
                            and HEX64.fullmatch(value['sha256']),'invalid_historical_hash_row')
                count+=1
        ops.require(count==row['rows'],'historical_row_count_changed')
        files[name]={'sha256':digest,'bytes':size,'rows':count}
    dumppath=folder/'postgres-original.dump'
    ops.require(backup['path']==str(dumppath),'dump_path_changed')
    digest,size=file_hash(dumppath,16*1024**3,header=b'PGDMP')
    ops.require(digest==backup['sha256']and size==backup['bytes'],'database_dump_changed')
    expected={str(root/'config'/n):n for n in ['editor.env','release.env']}
    ops.require(set(state['config_preimage_sha256'])==set(expected),'config_backup_scope_changed')
    for original,name in expected.items():
        digest=ops.sha(ops.safe_file(Path(original)))
        ops.require(digest==state['config_preimage_sha256'][original]
                    ==ops.sha(ops.safe_file(folder/name)),'original_config_changed')
    return state,{'dump_sha256':backup['sha256'],'dump_bytes':backup['bytes'],
                  'history_manifest_sha256':plan['expected_history_manifest_sha256'],'tables':files},hold_identity


def identity_sha(value):
    return ops.sha(json.dumps(value,sort_keys=True,separators=(',',':')).encode())


def writer_identity(rows):
    return sorted([{k:v for k,v in r.items()if k!='running'}for r in rows],key=lambda r:r['id'])


def verify_live(io,state):
    rows,db=io.inventory()
    ops.require(db==state['database'],'original_database_container_changed')
    ops.require(writer_identity(rows)==writer_identity(state['containers'])
                and not any(r['running']for r in rows),'original_writer_not_stopped')
    ops.require(len({r['service']for r in rows})==len(rows),'duplicate_old_writer_service')
    ops.require(ops.topology_hash(rows)==io.plan['expected_old_stopped_topology_sha256'],'live_old_topology_differs_from_plan')
    observed=[]
    for turn in range(2):
        counts=io.pg_counts();ops.zero(counts,no_clients=True);observed.append(counts)
        ops.require(counts['postmaster']==state['database_preflight']['postmaster']
                    and counts['sha256_probe']==ops.sha(b'zoj-history-probe'),'original_database_process_changed')
        if turn==0:time.sleep(io.plan['post_stop_poll_seconds'])
    return {'old_writer_containers':len(rows),'all_old_writers_stopped':True,
            'database_identity_unchanged':True,'direct_read_only_zero_observations':2,'other_pg_clients':0,
            'old_stopped_topology_sha256':ops.topology_hash(rows),'database_identity_sha256':identity_sha(db),'zero_observations':observed}


def verified_hold(io,plan,report):
    """Caller holds deploy.lock; this shared verification never unlinks anything."""
    state,evidence,identity=verify_persistent_evidence(io.root,plan)
    observations=verify_live(io,state)
    # Long dump hashing may have elapsed: repeat current config and exact hold preimage.
    for path,digest in state['config_preimage_sha256'].items():
        ops.require(ops.sha(ops.safe_file(Path(path)))==digest,'original_config_changed')
    hold=io.root/'config/recovery-required'
    private_json(hold,plan['expected_hold_sha256'])
    ops.require(file_identity(hold,2*1024**2)==identity,'hold_inode_or_bytes_changed')
    report.update(backup_evidence=evidence,live_checks=observations,
                  target_main_sha=plan['target_main_sha'],target_backend_main_sha=plan['target_backend_main_sha'],
                  root_proof_sha256=plan['root_proof_sha256'],
                  actual_hold_sha256=ops.sha(ops.safe_file(hold)),
                  actual_quiesced_journal_sha256=ops.sha(ops.safe_file(io.root/'backups'/('catalog-quiesce-'+plan['operation_nonce'])/'state.private.json')))
    return hold


def inspect_verified_hold(io,plan,report):
    validate_plan(plan,'inspect')
    verified_hold(io,plan,report)
    report.update(phase='inspected-owned-hold-retained-no-release',hold_retained=True,release_approved=False)


def release_verified_hold(io,plan,report):
    validate_plan(plan,'handoff')
    hold=verified_hold(io,plan,report)
    os.unlink(hold)
    report['owned_hold_unlinked']=True
    ops.sync_dir(hold.parent)
    ops.require(not hold.exists(),'recovery_hold_reappeared')
    report.update(hold_unlink_directory_fsynced=True,phase='owned-hold-released-no-writer-start')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--phase',choices=['inspect','handoff'],default='inspect');args=parser.parse_args()
    os.umask(0o077)
    temp=Path(os.environ['RUNNER_TEMP']).resolve(strict=True);parent=args.output.parent.resolve(strict=True)
    ops.require(parent!=temp and parent.is_relative_to(temp)and not parent.stat().st_mode&0o077,
                'private_runner_report_required')
    report={'passed':False,'phase':args.phase,'read_only':args.phase=='inspect','owned_hold_unlinked':False,
            'writer_start_or_resume':False,'database_mutation':False,'restore':False,
            'source_commit':os.environ.get('GITHUB_SHA'),'ops_source_sha256':ops.sha(Path(__file__).read_bytes()),
            'quiesce_dependency_sha256':ops.sha(Path(ops.__file__).read_bytes()),
            'sampled_at':datetime.now(timezone.utc).isoformat()}
    try:
        plan=json.loads(args.plan.read_bytes());validate_plan(plan,args.phase)
        root=Path(plan['deployment_root']).resolve(strict=True)
        ops.require(root==Path('/srv/zoj-editor'),'unexpected_deployment_root')
        io=ops.LiveIO(root,plan,report)
        with io.lock():
            if args.phase=='handoff':release_verified_hold(io,plan,report)
            else:inspect_verified_hold(io,plan,report)
        report['passed']=True
    except Exception as error:
        report['error_type']=type(error).__name__
        if isinstance(error,ops.OpsError)and re.fullmatch('[a-z_]+',str(error)):report['error_code']=str(error)
        report['automatic_recovery_or_writer_resume']=False
    ops.private_write(args.output,(json.dumps(report,sort_keys=True)+'\n').encode())
    return 0 if report['passed']else 1


if __name__=='__main__':raise SystemExit(main())
