from copy import deepcopy
from types import SimpleNamespace

from app.catalog_migration import migrated_document, migrate_project
from app.judge_catalog import ACTIVE_LANGUAGES, CATALOG_ID, CATALOG_DIGEST
from app.schema import Document, SourceFile
from app.db import SessionLocal, Problem, Revision, WorkingCopy
from app.package_reuse import compatible_package


def source(language):
    return {"name":"main.py","language":language,"sha256":"a"*64,"size":1}


def test_every_profile_is_valid_and_only_the_unversioned_python_alias_moves():
    for language in ACTIVE_LANGUAGES:
        assert SourceFile(**source(language)).language == language
    original={"info":{"name":"old"},"solutions":{"main.py":source("python3")},
              "files":{"check.c":{**source("c17"),"name":"check.c", "resource_policy":{"languages":["c17","python3"]}}},
              "language_resource_limits":{"python3":{"time_limit_ms":777},"python313":{"memory_limit_mb":512}}}
    saved=deepcopy(original)
    migrated=migrated_document(original)
    assert original == saved
    assert migrated_document(migrated) == migrated
    assert migrated["solutions"]["main.py"]["language"] == "python311"
    assert migrated["files"]["check.c"]["language"] == "c17"
    assert migrated["files"]["check.c"]["resource_policy"]["languages"] == ["c17","python311"]
    assert migrated["language_resource_limits"] == {"python311":{"time_limit_ms":777},"python313":{"memory_limit_mb":512}}
    assert migrated["catalog_digest"] == CATALOG_DIGEST


def test_migration_keeps_old_revision_and_user_edits_and_is_idempotent(owner,problem):
    with SessionLocal() as db:
        row=db.get(Problem,problem)
        historical={"info":{"name":"old"},"solutions":{"main.py":source("python3")},"files":{},"testsets":{}}
        row.document=deepcopy(historical)
        db.get(Revision,(problem,0)).document=deepcopy(historical)
        edited=deepcopy(historical);edited["info"]["name"]="Uncommitted edit"
        db.add(WorkingCopy(problem_id=problem,user_id=row.owner_id,base_revision=0,
                           base_document=deepcopy(historical),document=edited,version=7))
        db.commit()
        assert migrate_project(db,row)
        assert row.revision==1
        assert db.get(Revision,(problem,0)).document==historical
        current=db.get(Revision,(problem,1)).document
        assert current["solutions"]["main.py"]["language"]=="python311"
        working=db.get(WorkingCopy,(problem,row.owner_id))
        assert working.version==8 and working.base_revision==1
        assert working.document["info"]["name"]=="Uncommitted edit"
        assert working.base_document["info"]["name"]=="old"
        assert not migrate_project(db,row)
        assert working.version==8 and row.revision==1


def test_old_verified_package_is_not_a_new_catalog_attestation():
    job=SimpleNamespace(kind='package',revision=0,options={'verify':True},document_hash='a'*64,
                        document={'testsets':{'tests':{}}},status='completed',result={})
    item={'revision':0,'source_document_hash':'a'*64,'testsets':['tests']}
    assert not compatible_package(job,item,{'export_format':'zoj','verify':True})


def test_old_job_cannot_execute_or_create_a_fresh_catalog_attestation():
    import pytest
    from fastapi import HTTPException
    from app.agent_sandbox import require_agent_job
    from app.packages import build_package
    from app.zoj_package import build_zoj_package
    old = SimpleNamespace(options={'execution_transport':'agent','execution_backend':'zoj'}, kind='prepare')
    for operation in (lambda: require_agent_job(old), lambda: build_package(old, {}),
                      lambda: build_zoj_package(old, {})):
        with pytest.raises(HTTPException) as error:
            operation()
        assert error.value.status_code == 409
        assert error.value.detail['code'] == 'catalog_job_obsolete'


def test_worker_leaves_legacy_queue_receipts_untouched(owner, problem):
    from app.db import Job
    from app.worker import claim_job
    with SessionLocal() as db:
        current_problem = db.get(Problem, problem)
        old = Job(problem_id=problem, user_id=current_problem.owner_id, kind='verify',
                  document=current_problem.document, document_hash='a'*64, workspace_version=0,
                  revision=0, options={})
        db.add(old)
        db.commit()
        identifier = old.id
    assert claim_job() is None
    with SessionLocal() as db:
        saved = db.get(Job, identifier)
        assert saved.status == 'queued' and saved.lease is None and saved.started_at is None
