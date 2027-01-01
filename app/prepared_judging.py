"""Legacy shared checker warmup. Dedicated workers build lazily on demand."""
from .config import get_settings
from .resources import tool_files
import copy
import hashlib
import json
import logging
from pathlib import Path
import ssl
import time

import httpx
from sqlalchemy import select,update

from . import core_judge
from .db import PreparedWarm,SessionLocal,now
from .judge_catalog import assignment_profile
from .prepared_protocol import checker_spec,identity,MAX_CHECKER_BYTES,extract_checker


def shared_warmup_enabled():
    settings = get_settings()
    return not settings.preparation_enabled and not settings.judge_cache_enabled and core_judge.enabled()


def has_checker(doc):
    checker = doc.get("checker")
    if not checker:
        return False
    if checker.startswith("std::"):
        from .sandbox import VENDOR
        standard = checker[5:]
        return bool(standard and standard.isidentifier() and (VENDOR / (standard + ".cpp")).is_file())
    return bool(doc.get("files", {}).get(checker, {}).get("sha256"))


def signature(doc):
    files = {name: f for name, f in tool_files(doc).items() if name == doc.get("checker")
             or f.get("kind") == "resource" or (f.get("kind") == "aux" and f.get("attach_to_build") is not False)}
    return hashlib.sha256(json.dumps([doc.get('checker'),files],sort_keys=True).encode()).hexdigest()


def enqueue(db,problem_id,doc):
    if not shared_warmup_enabled():
        return
    row=db.get(PreparedWarm,problem_id)
    if not has_checker(doc):
        if row is not None:
            db.delete(row)
        return
    fingerprint=signature(doc)
    if row and row.fingerprint==fingerprint:return
    if row is None:
        row=PreparedWarm(problem_id=problem_id);db.add(row)
    row.document=copy.deepcopy(doc);row.fingerprint=fingerprint
    row.state='pending';row.attempts=0;row.updated_at=now();row.result={}


def payload(doc):
    from .judge_bridge import checker_files
    blobs,resources=checker_files(doc)
    for sha,path in blobs.items():
        try:core_judge.request('HEAD','/artifacts/'+sha,timeout=10)
        except Exception as error:
            from fastapi import HTTPException
            if not isinstance(error,HTTPException)or error.status_code!=404:raise
            core_judge.request('PUT','/artifacts/'+sha,package=path,raw=True)
    return {**assignment_profile('cpp17'),
        'submission':{'submission_id':'prepared','submission_kind':'bundle_warm','language':'cpp17','source_code':''},
        'package_files':[{**r,'original_filename':r['name'],'url':'artifact://'+r['sha256']}for r in resources],
        'testcases':[]}


def warm(doc):
    assignment=payload(doc)
    return core_judge.request('POST','/prepared',payload={'id':'prepare-'+identity(assignment),'assignment':assignment})


def seed():
    from .db import Problem,WorkingCopy
    with SessionLocal()as db:
        for problem in db.scalars(select(Problem).where(Problem.deleted.is_(False)).execution_options(yield_per=50)):
            latest=db.scalar(select(WorkingCopy).where(WorkingCopy.problem_id==problem.id)
                .order_by(WorkingCopy.updated_at.desc()).limit(1))
            enqueue(db,problem.id,latest.document if latest else problem.document)
        db.commit()


def dispatch_one():
    with SessionLocal()as db:
        row=db.scalar(select(PreparedWarm).where(
            ((PreparedWarm.state=='pending') & (PreparedWarm.updated_at<now()-5)) |
            ((PreparedWarm.state=='building') & (PreparedWarm.updated_at<now()-180))).order_by(PreparedWarm.updated_at).limit(1).with_for_update(skip_locked=True))
        if row is None:return
        pid,fingerprint,doc=row.problem_id,row.fingerprint,row.document
        if not has_checker(doc):
            db.delete(row)
            db.commit()
            return
        previous = row.result or {}
        row.state='building';row.updated_at=now();row.attempts+=1
        attempt=row.attempts;db.commit()
    try:
        key = previous.get("checker_key")
        if key and previous.get("checker_state") == "pending":
            response = core_judge.request("GET", "/checkers/" + key)
            result = {**previous, "checker_state": response.get("state")}
        else:
            result = warm(doc)
        state = {"ready": "ready", "pending": "pending"}.get(result.get("checker_state"), "failed")
    except Exception as error:
        result={'error':type(error).__name__};state='pending'if attempt<3 else'failed'
    with SessionLocal()as db:
        db.execute(update(PreparedWarm).where(PreparedWarm.problem_id==pid,PreparedWarm.fingerprint==fingerprint,
            PreparedWarm.state=='building',PreparedWarm.attempts==attempt)
            .values(state=state,result=result,updated_at=now()));db.commit()


def run(stop,drain,idle):
    if not shared_warmup_enabled():return
    seeded=False
    while not stop.is_set():
        try:
            if not drain.is_set():
                idle.clear()
                # Match the mail/coordinator handoff: drain may arrive between
                # the initial check and clearing the idle receipt.
                if not stop.is_set()and not drain.is_set():
                    if not seeded:seed();seeded=True
                    dispatch_one()
        except Exception:
            logging.getLogger(__name__).exception('Checker preparation deferred')
        finally:
            idle.set()
        stop.wait(1)


def program(pipeline,name):
    if not shared_warmup_enabled():return None
    if any(f.get('resource_policy')for f in pipeline.doc.get('files',{}).values()):return None
    from .judge_bridge import checker_files
    _,resources=checker_files(pipeline.doc)
    assignment={**assignment_profile('cpp17'),'package_files':[{**r,'original_filename':r['name']}for r in resources]}
    spec=checker_spec(assignment)
    if not spec:return None
    key=identity(spec)
    status=core_judge.request('GET','/checkers/'+key)
    if status.get('state')!='ready':return None
    settings=get_settings()
    folder=pipeline.sandbox.new_folder();archive=folder/'checker.zip'
    url=settings.core_judge_api_url.rstrip('/')+'/judge/v1/editor/checkers/'+key+'/artifact'
    verify=ssl.create_default_context(cafile=settings.core_judge_ca_file)if settings.core_judge_ca_file else True
    try:
        digest=hashlib.sha256();count=0
        with httpx.Client(verify=verify,trust_env=False,follow_redirects=False,timeout=120)as client:
            with client.stream('GET',url,headers={'Authorization':'Bearer '+settings.core_judge_token.get_secret_value()})as response:
                response.raise_for_status()
                with archive.open('wb')as out:
                    for block in response.iter_bytes(1024**2):
                        pipeline.sandbox.check_cancelled();count+=len(block)
                        if count>MAX_CHECKER_BYTES:raise ValueError('checker package exceeds limit')
                        digest.update(block);out.write(block)
        if digest.hexdigest()!=status['sha256']or count!=status['size']:raise ValueError('checker checksum differs')
        artifacts=folder/'artifacts'
        manifest=extract_checker(archive,artifacts,spec,pipeline.sandbox.check_cancelled)
        from .runtime_policy import compilation_plan
        from .sandbox import Program
        from .judge_catalog import CATALOG_DIGEST
        plan=compilation_plan(spec['language'],Path('.'),source_name=manifest['source_name'],output_name='checker',entrypoint=pipeline.doc.get('files',{}).get(name,{}).get('entry_class')or manifest['entrypoint'])
        return Program(name,spec['language'],artifacts,plan.run,plan.profile_id,CATALOG_DIGEST)
    finally:
        archive.unlink(missing_ok=True)
