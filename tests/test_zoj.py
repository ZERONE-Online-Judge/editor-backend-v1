import copy
import hashlib
import io
import json
import os
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
import pytest
from app.db import Access, Job, Problem, Revision, SessionLocal, User, WorkingCopy
from app.demo import populate
from app.domain import document_hash
from app.zoj_package import build_zoj_package, check_compatibility
from app.config import get_settings
from app import zoj
from app.judge_catalog import CATALOG_ID, CATALOG_DIGEST


def saved_package(problem, owner, languages=None, default='korean', limits=None):
    with SessionLocal() as db:
        p=db.get(Problem,problem);p.document=populate(db,p)
        if limits:
            p.document['info'].update(limits)
        if languages:
            p.document['statements'] = languages
        db.get(Revision,(problem,0)).document=copy.deepcopy(p.document)
        u=db.get(User,p.owner_id)
        job=Job(problem_id=problem,user_id=u.id,kind='package',status='completed',document=p.document,
                document_hash=document_hash(p.document),workspace_version=0,revision=0,
                options={'catalog_id':CATALOG_ID,'catalog_digest':CATALOG_DIGEST,'export_format':'zoj','testset':'tests','statement_language':default,'verify':True})
        db.add(job);db.flush()
        package=build_zoj_package(job,{'tests':list(p.document['testsets']['tests']['tests'].values())})
        job.result={'package':package};db.commit()
        return job.id, get_settings().data_dir/'packages'/(job.id+'.zip')


@pytest.mark.parametrize('time_ms,memory_mb', [(250, 4), (15000, 4), (15000, 1024)])
def test_all_editor_base_limits_export_without_rounding(owner, problem, time_ms, memory_mb):
    from app.schema import Info

    limits = {'time_limit_ms': time_ms, 'memory_limit_mb': memory_mb}
    # Exercise authoring validation and the real ZIP adapter together.
    assert Info.model_validate({'name': 'Boundary', **limits}).time_limit_ms == time_ms
    _, path = saved_package(problem, owner, limits=limits)
    with zipfile.ZipFile(path) as package:
        exported = json.loads(package.read('manifest.json'))['problem']
    assert exported['time_limit_ms'] == time_ms
    assert exported['memory_limit_mb'] == memory_mb
    if os.environ.get('ZOJ_BASE_LIMIT_ARTIFACTS'):
        target = Path(os.environ['ZOJ_BASE_LIMIT_ARTIFACTS']) / f'editor-{time_ms}ms-{memory_mb}mib.zip'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())


def test_zoj_package_enforces_editor_individual_file_limit(owner, problem, monkeypatch):
    from app import zoj_package

    settings = get_settings()
    monkeypatch.setattr(settings, "max_upload_bytes", 1024**2)
    monkeypatch.setattr(zoj_package, "read_blob", lambda _: b"x" * (settings.max_upload_bytes + 1))
    with pytest.raises(ValueError, match="1MiB"):
        saved_package(problem, owner)


def test_all_authored_languages_are_visible_in_native_zoj_fields(owner, problem):
    from app.schema import Statement
    languages = {
        'korean': Statement(name='합', legend='한국어 본문 ![그림](diagram.png)', input='두 정수', output='합', notes='한국어 노트', tutorial='한국어 해설').model_dump(),
        'english': Statement(name='Sum in English', legend='Compute $a+b$. ![Diagram](diagram.png)', input='Two integers', output='Their sum', notes='English note', tutorial='Add both integers').model_dump(),
    }
    # Populate once, then attach a statement image to both language versions.
    saved_package(problem, owner)
    from app.storage import put_blob
    from app.schema import SourceFile
    with SessionLocal() as db:
        p = db.get(Problem, problem)
        blob = put_blob(db, problem, b'\x89PNG\r\n\x1a\nfixture')
        p.document['files']['diagram.png'] = SourceFile(name='diagram.png', sha256=blob['sha256'], size=blob['size'], kind='statement').model_dump()
        # JSON columns require a new assigned object to persist nested mutations.
        doc = copy.deepcopy(p.document)
        doc['statements'] = languages
        p.document = doc
        u = db.get(User, p.owner_id)
        job = Job(problem_id=problem, user_id=u.id, kind='package', status='completed', document=doc,
                  document_hash=document_hash(doc), workspace_version=0, revision=0,
                  options={'catalog_id':CATALOG_ID,'catalog_digest':CATALOG_DIGEST,'export_format':'zoj','testset':'tests','statement_language':'english','verify':True})
        db.add(job); db.flush()
        package = build_zoj_package(job, {'tests': list(doc['testsets']['tests']['tests'].values())})
        job.result={'package':package}; db.commit()
        path = get_settings().data_dir/'packages'/(job.id+'.zip')
    with zipfile.ZipFile(path) as z:
        manifest = json.loads(z.read('manifest.json'))
        fields = manifest['problem']
        assert fields['default_statement_language'] == 'en' and fields['title'] == 'Sum in English'
        assert set(fields['statement_translations']) == {'ko'}
        assert fields['editorial_translations'] == {'ko': '한국어 해설'}
        snapshot = next(a for a in manifest['assets'] if a['original_filename'] == 'editor-project.json')
        assert snapshot['category'] == 'package-files/package-resource'
        for text in [fields['statement'], fields['statement_translations']['ko']['statement']]:
            assert 'asset://' in text
            meta = json.loads(text.split('<!--ZOJ_META:', 1)[1].split('-->')[0])
            assert meta['examples'][0]['input'] == '1 2\n'
        assert fields['statement_translations']['ko']['title'] == '합'
    restored = owner.post('/api/imports?name=Multilingual&slug=multilingual', content=path.read_bytes())
    assert restored.status_code == 201, restored.text
    result = owner.get('/api/problems/'+restored.json()['id']).json()
    assert result['document']['statements'] == languages
    if os.environ.get('ZOJ_MULTILINGUAL_ARTIFACT'):
        Path(os.environ['ZOJ_MULTILINGUAL_ARTIFACT']).write_bytes(path.read_bytes())


def test_export_rejects_language_alias_collisions_before_queuing(owner, problem):
    from fastapi import HTTPException
    saved_package(problem, owner)
    with SessionLocal() as db:
        doc = copy.deepcopy(db.get(Problem, problem).document)
    doc['statements']['EN'] = copy.deepcopy(doc['statements']['korean'])
    doc['statements']['english'] = copy.deepcopy(doc['statements']['korean'])
    with pytest.raises(HTTPException) as error:
        check_compatibility(doc, {'statement_language': 'korean'})
    assert error.value.detail['code'] == 'zoj_incompatible'


def test_zoj_manifest_assets_samples_checksum_and_editor_roundtrip(owner,problem):
    job_id,path=saved_package(problem,owner)
    with zipfile.ZipFile(path) as z:
        m=json.loads(z.read('manifest.json'))
        assert m['format']=='zoj-problem' and m['version']==1
        assert set(z.namelist())=={'manifest.json',*(f['path'] for f in m['files'])}
        for f in m['files']:
            data=z.read(f['path']);assert len(data)==f['size'];assert hashlib.sha256(data).hexdigest()==f['sha256']
        assert len(m['testcase_sets'][0]['testcases'])==3 and m['testcase_sets'][0]['is_active']
        meta=json.loads(m['problem']['statement'].split('<!--ZOJ_META:',1)[1].split('-->')[0])
        assert meta['examples'][0]['input']=='1 2\n' and meta['examples'][0]['output']=='3\n'
        categories={a['category'] for a in m['assets']}
        assert {'package-files/checker','package-files/validator','package-files/main-solution','verification-solutions/wrong_answer','package-files/package-resource'}<=categories
    folder=owner.post('/api/folders',json={'name':'복원'}).json()['id']
    response=owner.post('/api/imports?name=복원&slug=restored&folder_id='+folder,content=path.read_bytes())
    assert response.status_code==201,response.text
    restored=owner.get('/api/problems/'+response.json()['id']).json()
    assert restored['document']['validator_tests'] and restored['document']['solutions']['wrong.py']['tag']=='WA'
    assert restored['problem']['folder_id']==folder


def test_selected_sets_merge_into_one_active_zoj_dataset_and_restore_original_sets(owner, problem):
    saved_package(problem, owner)
    with SessionLocal() as db:
        p = db.get(Problem, problem)
        doc = copy.deepcopy(p.document)
        doc['testsets']['tle'] = copy.deepcopy(doc['testsets']['tests'])
        doc['testsets']['unused'] = copy.deepcopy(doc['testsets']['tests'])
        job = Job(problem_id=problem, user_id=p.owner_id, kind='package', status='completed', document=doc,
                  document_hash=document_hash(doc), workspace_version=0, revision=0,
                  options={'catalog_id':CATALOG_ID,'catalog_digest':CATALOG_DIGEST,'export_format': 'zoj', 'testset': 'tests', 'testsets': ['tests', 'tle'],
                           'statement_language': 'korean', 'verify': True})
        db.add(job); db.flush()
        package = build_zoj_package(job, {name: list(doc['testsets'][name]['tests'].values()) for name in ['tests', 'tle']})
        path = get_settings().data_dir / 'packages' / (job.id + '.zip')
        assert package['testsets'] == ['tests', 'tle']
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        assert len(manifest['testcase_sets']) == 1
        active = manifest['testcase_sets'][0]
        assert active['is_active']
        assert [case['display_order'] for case in active['testcases']] == [1, 2, 3, 4, 5, 6]
        assert [archive.read(case['input']) for case in active['testcases'][:3]] == [archive.read(case['input']) for case in active['testcases'][3:]]
        for item in manifest['files']:
            assert hashlib.sha256(archive.read(item['path'])).hexdigest() == item['sha256']
    response = owner.post('/api/imports?name=Selected&slug=selected', content=path.read_bytes())
    assert response.status_code == 201, response.text
    restored = owner.get('/api/problems/' + response.json()['id']).json()['document']
    assert set(restored['testsets']) == {'tests', 'tle', 'unused'}
    if os.environ.get('ZOJ_SELECTED_SETS_ARTIFACT'):
        Path(os.environ['ZOJ_SELECTED_SETS_ARTIFACT']).write_bytes(path.read_bytes())


@pytest.mark.parametrize("mode", ["points", "unsupported_checker"])
def test_export_rejects_unsupported_judging_instead_of_silently_changing_it(owner,problem,mode):
    saved_package(problem,owner)
    state=owner.get('/api/problems/'+problem).json()
    if mode=='points':
        state['document']['info']['points_enabled']=True
    else:
        state['document']['checker']='validator.cpp'
        state['document']['files']['validator.cpp']['language']='text'
    response=owner.put('/api/problems/'+problem+'/working-copy',json={'version':state['version'],'document':state['document']})
    assert response.status_code==200
    owner.post('/api/problems/'+problem+'/commit',json={'version':response.json()['version'],'message':'부분점수'})
    state=owner.get('/api/problems/'+problem).json()
    r=owner.post('/api/problems/'+problem+'/jobs',json={'kind':'package','version':state['version'],'options':{'export_format':'zoj'}})
    assert r.status_code==400 and r.json()['error']['code']=='zoj_incompatible'


def test_publish_checks_write_access_revision_and_artifact_and_reuses_request(owner,clients,problem,monkeypatch):
    job_id,path=saved_package(problem,owner)
    writer=clients('writer')
    with SessionLocal() as db:
        db.add(Access(problem_id=problem,user_id=db.query(User).filter_by(handle='writer').one().id,role='READ'));db.commit()
    values={'job_id':job_id,'contest_id':str(uuid.uuid4()),'division_id':str(uuid.uuid4()),'problem_code':'A'}
    calls=[]
    def send(method,route,user,package=None,sha=None):
        calls.append((method,route,user.email,sha))
        return {'problem_id':str(uuid.uuid4()),'title':'두 수의 합'}
    monkeypatch.setattr(zoj,'remote',send)
    assert writer.post('/api/problems/'+problem+'/publish-zoj',json=values).status_code==403
    assert owner.post('/api/problems/'+problem+'/publish-zoj',json={**values,'email':'another@example.com'}).status_code==422
    first=owner.post('/api/problems/'+problem+'/publish-zoj',json=values);assert first.status_code==200,first.text
    second=owner.post('/api/problems/'+problem+'/publish-zoj',json=values);assert second.status_code==200
    assert calls[0][1]==calls[1][1] and calls[0][2]=='author@example.com'
    assert len(owner.get('/api/problems/'+problem+'/zoj-publications').json())==1
    with SessionLocal() as db:
        access = db.query(Access).filter_by(problem_id=problem, user_id=db.query(User).filter_by(handle='writer').one().id).one()
        access.role = 'WRITE'
        # Neither the author nor a writer can bypass mandatory verification.
        row = db.get(Job, job_id)
        row.result = {**row.result, 'package': {**row.result['package'], 'verified': False}}
        db.commit()
    before = len(calls)
    assert writer.post('/api/problems/'+problem+'/publish-zoj',json=values).status_code==409
    assert owner.post('/api/problems/'+problem+'/publish-zoj',json=values).status_code==409
    assert len(calls) == before
    with SessionLocal() as db:
        row = db.get(Job, job_id)
        row.result = {**row.result, 'package': {**row.result['package'], 'verified': True}}
        db.commit()
    assert writer.post('/api/problems/'+problem+'/publish-zoj',json=values).status_code==200
    assert calls[-1][2] == 'writer@example.com'
    with SessionLocal() as db:
        db.query(Access).filter_by(problem_id=problem, user_id=db.query(User).filter_by(handle='writer').one().id).one().role = 'READ'
        db.commit()
    assert writer.post('/api/problems/'+problem+'/publish-zoj',json=values).status_code==403
    path.write_bytes(b'changed')
    assert owner.post('/api/problems/'+problem+'/publish-zoj',json=values).status_code==409
    with SessionLocal() as db:
        p=db.get(Problem,problem);p.revision+=1;db.commit()
    assert owner.post('/api/problems/'+problem+'/publish-zoj',json=values).json()['error']['code']=='stale_package'


def test_unconfigured_service_and_fixed_server_targets(owner):
    assert owner.get('/api/zoj/contests').json()['configured'] is False
    from app.config import Settings
    for url in ['https://zoj.kr/api?key=1','http://user:pass@host/api','https://zoj.kr/api/../auth']:
        with pytest.raises(ValueError): Settings(zoj_api_url=url)


def test_verified_package_update_previews_target_and_records_same_problem(owner,problem,monkeypatch):
    job_id,path=saved_package(problem,owner)
    cid,pid,division=str(uuid.uuid4()),str(uuid.uuid4()),str(uuid.uuid4())
    values={'job_id':job_id,'contest_id':cid,'target_problem_id':pid}
    calls=[]
    def send(method,route,user,package=None,sha=None):
        calls.append((route,user.email,sha))
        assert package==path and sha==hashlib.sha256(path.read_bytes()).hexdigest()
        if route.endswith(':preview'):
            return {'target_hash':'c'*64,'archive_sha256':sha}
        return {'problem':{'problem_id':pid,'division_id':division,'problem_code':'B','title':'Updated'},
                'backup_url':f'/api/operator/contests/{cid}/problems/{pid}/package-backups/'+('d'*64),'official_results_unchanged':True}
    monkeypatch.setattr(zoj,'remote',send)
    response=owner.post(f'/api/problems/{problem}/zoj-updates:preview',json=values)
    assert response.status_code==200,response.text
    options={**values,**response.json(),'reason':'Fix test','confirm_running':True}
    result=owner.post(f'/api/problems/{problem}/zoj-updates',json=options)
    assert result.status_code==200,result.text
    assert result.json()['problem']['problem_id']==pid
    assert 'confirm_running=true' in calls[-1][0] and 'target_hash='+('c'*64) in calls[-1][0]
    rows=owner.get(f'/api/problems/{problem}/zoj-publications').json()
    assert len(rows)==1 and rows[0]['result']['kind']=='update' and rows[0]['result']['problem_id']==pid
    assert owner.post(f'/api/problems/{problem}/zoj-updates',json={**options,'archive_sha256':'0'*64}).status_code==409
    assert len(calls)==2
    with SessionLocal() as db:
        job=db.get(Job,job_id);job.result={**job.result,'package':{**job.result['package'],'verified':False}};db.commit()
    assert owner.post(f'/api/problems/{problem}/zoj-updates:preview',json=values).status_code==409
    assert owner.post(f'/api/problems/{problem}/zoj-updates',json=options).status_code==409
    assert len(calls)==2


@pytest.mark.parametrize('role,allowed', [('EDITOR',True), ('ADMIN',True), ('REVIEWER',False), ('TRANSLATOR',False), ('VIEWER',False)])
def test_publish_uses_current_inherited_write_access_and_callers_zoj_identity(owner, clients, problem, monkeypatch, role, allowed):
    from test_shared_folders import shared, join
    job_id, _ = saved_package(problem, owner)
    space = shared(owner)
    member = clients('member')
    join(owner, member, space, role, 'member')
    assert owner.post('/api/folders/move-problems', json={'problem_ids':[problem], 'folder_id':space, 'share_confirmed':True}).status_code == 200
    calls = []
    def send(method, route, user, package=None, sha=None):
        calls.append(user.email)
        return {'problem_id':str(uuid.uuid4()), 'title':'Shared'}
    monkeypatch.setattr(zoj, 'remote', send)
    values = {'job_id':job_id,'contest_id':str(uuid.uuid4()),'division_id':str(uuid.uuid4()),'problem_code':'A'}
    response = member.post('/api/problems/'+problem+'/publish-zoj',json=values)
    assert response.status_code == (200 if allowed else 403), response.text
    assert calls == (['member@example.com'] if allowed else [])
    if allowed:
        ident = member.get('/api/auth/me').json()['id']
        assert owner.put(f'/api/shared-folders/{space}/members/{ident}',json={'role':'VIEWER'}).status_code == 200
        assert member.post('/api/problems/'+problem+'/publish-zoj',json=values).status_code == 403


def test_write_access_never_bypasses_zoj_contest_permissions(owner, clients, problem, monkeypatch):
    from app.domain import fail
    job_id, _ = saved_package(problem, owner)
    writer = clients('writer')
    assert owner.put(f'/api/problems/{problem}/accesses', json={'login':'writer','role':'WRITE'}).status_code == 200
    def denied(method, route, user, package=None, sha=None):
        assert user.email == 'writer@example.com'
        fail('scope_denied', 'ZOJ 대회 문제 등록 권한이 없습니다.', 403)
    monkeypatch.setattr(zoj, 'remote', denied)
    values = {'job_id':job_id,'contest_id':str(uuid.uuid4()),'division_id':str(uuid.uuid4()),'problem_code':'A'}
    response = writer.post(f'/api/problems/{problem}/publish-zoj',json=values)
    assert response.status_code == 403 and response.json()['error']['code'] == 'scope_denied'


def test_editor_restore_survives_zoj_reexported_file_paths(owner,problem):
    _,path=saved_package(problem,owner)
    with zipfile.ZipFile(path) as z:
        manifest=json.loads(z.read('manifest.json'))
        files={n:z.read(n) for n in z.namelist() if n!='manifest.json'}
    renamed={name:'reexport/'+name for name in files}
    for f in manifest['files']:f['path']=renamed[f['path']]
    for a in manifest['assets']:a['file']=renamed[a['file']]
    for s in manifest['testcase_sets']:
        for t in s['testcases']:
            for field in ['input','output']:t[field]=renamed[t[field]]
    result=io.BytesIO()
    with zipfile.ZipFile(result,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('manifest.json',json.dumps(manifest).encode())
        for name,data in files.items():z.writestr(renamed[name],data)
    response=owner.post('/api/imports?name=Returned&slug=returned-from-zoj',content=result.getvalue())
    assert response.status_code==201,response.text
    restored=owner.get('/api/problems/'+response.json()['id']).json()['document']
    assert len(restored['testsets']['tests']['tests'])==3 and restored['solutions']['wrong.py']['tag']=='WA'


def test_destination_list_uses_authenticated_user_and_validated_id(owner, client, monkeypatch):
    contest_id=str(uuid.uuid4()); calls=[]
    def remote(method,path,user):
        calls.append((method,path,user.email)); return {"problems":[]}
    monkeypatch.setattr(zoj,'remote',remote)
    path=f'/api/zoj/contests/{contest_id}/problems'
    assert client.get(path).status_code==401
    assert owner.get(path).json()=={"problems":[]}
    assert calls==[("GET",f'/api/editor/contests/{contest_id}/problems','author@example.com')]
    assert owner.get('/api/zoj/contests/invalid/problems').status_code==422
