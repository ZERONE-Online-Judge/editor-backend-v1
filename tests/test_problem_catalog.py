import copy

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.db import Access, Placement, Problem, SessionLocal, User, WorkingCopy
from app.schema import empty_document
from test_shared_folders import shared, join, add_problem


def seed(owner, count=65):
    user_id = owner.get('/api/auth/me').json()['id']
    folder = owner.post('/api/folders', json={'name': '모음'}).json()['id']
    with SessionLocal() as db:
        for index in range(count):
            doc = empty_document(f'문제 {index}')
            doc['statements']['korean']['legend'] = '본문' * 2000
            problem = Problem(owner_id=user_id, slug=f'paper-{index}', document=doc, updated_at=index)
            db.add(problem)
            db.flush()
            db.add(Access(problem_id=problem.id, user_id=user_id, role='OWNER'))
            if index < 45:
                db.add(Placement(user_id=user_id, problem_id=problem.id, folder_id=folder))
        db.commit()
    return folder


def test_bounded_pages_counts_and_global_search(owner):
    folder = seed(owner)
    loaded = []
    def on_load(session, instance):
        if isinstance(instance, Problem):
            loaded.append(instance.id)
    event.listen(Session, 'loaded_as_persistent', on_load)
    try:
        response = owner.get('/api/problems/catalog')
    finally:
        event.remove(Session, 'loaded_as_persistent', on_load)
    assert response.status_code == 200, response.text
    first = response.json()
    assert len(first['items']) == len(loaded) == 20
    assert first['total'] == first['navigation']['total'] == 65
    assert first['navigation']['folders'] == {folder: 45, 'root': 20}
    assert first['items'][0]['name'] == '문제 64'
    assert all('document' not in row for row in first['items'])
    second = owner.get('/api/problems/catalog?page=2').json()
    assert len(second['items']) == 20
    assert not {x['id'] for x in first['items']} & {x['id'] for x in second['items']}
    filtered = owner.get('/api/problems/catalog', params={'location': folder}).json()
    assert filtered['total'] == 45 and len(filtered['items']) == 20
    assert all(x['folder_id'] == folder for x in filtered['items'])
    assert owner.get('/api/problems/catalog?location=root').json()['total'] == 20
    result = owner.get('/api/problems/catalog', params={'location': folder, 'q': '문제 6'}).json()
    assert result['total'] == 6  # Searches every folder, as the search label says.
    assert owner.get('/api/problems/catalog?q=%25').json()['total'] == 0
    last = owner.get('/api/problems/catalog?page=999').json()
    assert last['page'] == 4 and len(last['items']) == 5
    assert owner.get('/api/problems/catalog?page_size=101').status_code == 422


def test_visibility_scopes_revocation_and_private_working_search(owner, clients):
    space = shared(owner)
    member, outsider = clients('member'), clients('outsider')
    join(owner, member, space, 'EDITOR', 'member')
    pid = add_problem(owner, space)
    state = member.get(f'/api/problems/{pid}').json()
    doc = copy.deepcopy(state['document'])
    doc['info']['name'] = '비공개 작업명'
    assert member.put(f'/api/problems/{pid}/working-copy', json={'version': state['version'], 'document': doc}).status_code == 200
    assert member.get('/api/problems/catalog?q=비공개').json()['total'] == 1
    assert owner.get('/api/problems/catalog?q=비공개').json()['total'] == 0
    assert outsider.get('/api/problems/catalog').json()['total'] == 0
    assert member.get('/api/problems/catalog?scope=mine').json()['total'] == 0
    assert member.get('/api/problems/catalog?scope=shared').json()['total'] == 1
    assert owner.get('/api/problems/catalog?scope=mine').json()['total'] == 1
    assert member.get('/api/problems/catalog').json()['navigation']['folders'] == {space: 1}
    member_id = member.get('/api/auth/me').json()['id']
    assert owner.put(f'/api/problems/{pid}/accesses', json={'login': 'member', 'role': 'READ'}).status_code == 200
    assert owner.delete(f'/api/shared-folders/{space}/members/{member_id}').status_code == 200
    result = member.get('/api/problems/catalog').json()
    assert result['total'] == 1 and result['items'][0]['name'] == '공동 문제'
    assert member.get('/api/problems/catalog?q=비공개').json()['total'] == 0
    assert result['navigation']['folders'] == {'root': 1}


def test_deleted_projects_are_separate(owner):
    seed(owner, 2)
    with SessionLocal() as db:
        problem = db.scalar(select(Problem).where(Problem.slug == 'paper-0'))
        problem.deleted = True
        db.commit()
    assert owner.get('/api/problems/catalog').json()['total'] == 1
    deleted = owner.get('/api/problems/catalog?deleted=true').json()
    assert deleted['total'] == 1 and deleted['items'][0]['slug'] == 'paper-0'
    assert deleted['navigation']['total'] == 1
