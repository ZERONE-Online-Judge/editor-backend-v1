"""Saved Editor checker builds are shared with actual judge snapshots."""
import copy
from sqlalchemy import select
from app.db import SessionLocal,Problem,PreparedWarm
from app.prepared_judging import enqueue,payload,signature
from app.judge_bridge import checker_files,judge_files
from app.prepared_protocol import checker_spec,identity
from test_judge_bridge import fixture_data


def test_saved_checker_identity_ignores_solutions_but_tracks_resources(problem,tmp_path,monkeypatch):
    from app import core_judge
    monkeypatch.setattr(core_judge,'enabled',lambda:True)
    p=fixture_data(problem,tmp_path)
    doc=p.doc
    with SessionLocal()as db:
        enqueue(db,problem,doc);db.commit()
        row=db.get(PreparedWarm,problem);first=row.fingerprint
        row.state='ready';db.commit()
        changed=copy.deepcopy(doc);changed['solutions']['main.cpp']['sha256']='a'*64
        enqueue(db,problem,changed);db.commit()
        assert db.get(PreparedWarm,problem).state=='ready'
        changed=copy.deepcopy(doc);changed['checker']='std::lcmp'
        enqueue(db,problem,changed);db.commit();db.expire_all()
        assert db.get(PreparedWarm,problem).state=='pending'
        assert db.get(PreparedWarm,problem).fingerprint!=first
        assert len(db.scalars(select(PreparedWarm)).all())==1


def test_warm_and_snapshot_have_identical_checker_inputs(problem,tmp_path,monkeypatch):
    from app import core_judge
    from fastapi import HTTPException
    monkeypatch.setattr(core_judge,'enabled',lambda:True)
    requests=[]
    def request(method,path,**kwargs):
        requests.append((method,path))
        if method=='HEAD':raise HTTPException(404,'missing')
        return {}
    monkeypatch.setattr(core_judge,'request',request)
    p=fixture_data(problem,tmp_path)
    warmed=payload(p.doc)
    _,resources=judge_files(p,'main.cpp')
    spec=checker_spec({'package_files':[{**r,'original_filename':r['name']}for r in resources]})
    assert identity(checker_spec(warmed))==identity(spec)
    assert warmed['submission']['source_code']==''
    assert all(item['url'].startswith('artifact://')for item in warmed['package_files'])
    assert requests and any(method=='PUT'for method,_ in requests)
