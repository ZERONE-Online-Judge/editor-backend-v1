"""Mail content for Editor invitations and collaboration grants."""

from datetime import datetime
from html import escape
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

PERMISSION_LABELS = {
    'edit_info': '기본 정보 수정', 'edit_statements': '지문 수정',
    'edit_files': '파일·리소스 수정', 'edit_solutions': '풀이 수정',
    'edit_tests': '테스트 수정', 'edit_materials': '검수 자료 수정',
    'translate': '번역', 'execute': '검증 실행', 'render': '미리보기·인쇄',
    'prepare': '입력·정답 생성', 'package': '패키지 내보내기',
    'publish': 'ZOJ 문제 등록·업데이트', 'issues': '이슈 작성',
    'manage_access': '협업 권한 관리', 'manage_folders': '폴더 관리',
    'create_problems': '문제 생성',
}
SEOUL = ZoneInfo('Asia/Seoul')


def message(email, event, public_origin):
    kind = event['kind']
    resource = event['resource_name']
    actor = event['actor_name']
    invitation = kind == 'folder_invitation'
    problem = kind == 'problem_access'
    title = {
        'problem_access': '문제 협업 권한이 부여되었습니다',
        'folder_invitation': '팀 폴더에 초대되었습니다',
        'folder_access': '팀 폴더 권한이 추가되었습니다',
    }[kind]
    url = public_origin.rstrip('/') + '/problems'
    if problem:
        url += '/' + event['resource_id']
    elif not invitation:
        url += '?folder=' + event['resource_id']

    if invitation:
        introduction = f'{actor} 님이 「{resource}」에 초대했습니다.'
        instructions = '초대받은 이메일로 ZOJ에 로그인한 뒤 문제 목록 위의 팀 폴더 초대를 수락하세요.'
    else:
        introduction = f'{actor} 님이 「{resource}」에 협업 권한을 부여했습니다.'
        instructions = '권한을 받은 이메일로 ZOJ에 로그인하면 해당 자료를 확인할 수 있습니다.'
    permissions = ' · '.join(['읽기', *(
        label for key, label in PERMISSION_LABELS.items() if key in event['permissions']
    )])
    detail = [('문제' if problem else '팀 폴더', resource), ('초대한 사람', actor), ('부여된 권한', permissions)]
    if invitation:
        expiry = datetime.fromtimestamp(event['expires_at'], SEOUL)
        detail.append(('초대 만료', f'{expiry.year}년 {expiry.month}월 {expiry.day}일 {expiry:%H:%M} KST'))

    lines = [introduction, instructions, '', *(f'{label}: {value}' for label, value in detail), f'바로가기: {url}']
    paragraphs = ''.join(f'<p>{escape(line)}</p>' for line in lines[:-1] if line)
    action = '초대 확인하기' if invitation else 'Editor에서 확인하기'
    body_html = (
        '<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width, initial-scale=1"></head>'
        '<body style="margin:0;background:#f1f2f7;color:#252d43;font:15px/1.7 sans-serif">'
        '<main style="max-width:560px;margin:24px auto;background:white;padding:24px">'
        '<p style="color:#6751b4;font-weight:bold">ZOJ EDITOR</p>'
        f'<h1 style="font-size:24px">{escape(title)}</h1>{paragraphs}'
        f'<p><a href="{escape(url)}" style="color:#674dd5;font-weight:bold">{action}</a></p>'
        f'<p style="overflow-wrap:anywhere;color:#737b8f">{escape(url)}</p></main></body></html>'
    )
    return {
        'delivery_id': str(uuid5(NAMESPACE_URL, 'zoj-editor-access:' + event['event_id'])),
        'recipient': email.lower(),
        'subject': f'[ZOJ Editor] {title}: {resource}',
        'body_text': '\n'.join(lines),
        'body_html': body_html,
        **({'expires_at': event['expires_at']} if invitation else {}),
    }
