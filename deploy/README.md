# Editor 독립 서버 배포

## GitHub Actions 전용 러너

새 Editor 서버에 저장소별 러너 2개를 등록합니다. 기존 ZOJ 러너는
재사용하지 않습니다. `deploy/setup-runners.sh`는 Ubuntu 24.04 x86_64용이며
Docker·Compose·전용 `editor-runner` 계정과 서비스를 설치합니다. 등록
토큰은 mode 600 파일로 전달하고 설치 종료 시 삭제합니다.

- 백엔드: `zoj-editor-backend`, `zoj-editor,editor-backend` 레이블
- 프런트엔드: `zoj-editor-frontend`, `zoj-editor,editor-frontend` 레이블
- 환경변수: `/srv/zoj-editor/config/editor.env` (Git 외부, mode 600)
- 러너 디렉터리: `/srv/zoj-editor/runners/backend`, `frontend`

설치 방식과 토큰 유효기간은
[GitHub 공식 러너 등록 문서](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners)를
따릅니다. 공개 저장소의 PR·기능 브랜치는 GitHub 호스팅 러너에서만
실행합니다. 운영 러너는 검증을 통과한 `main` 배포와 관리자가 수동 실행한
고정된 러너 점검 작업만 실행합니다. Docker 그룹은 호스트 제어 권한이므로
저장소 관리자와 운영 `main` 변경 권한을 제한해야 합니다.
[GitHub 보안 안내](https://docs.github.com/en/actions/reference/security/secure-use)를
참고하세요.

`integration/editor-v1`은 검토용이며 자동 운영 배포를 하지 않습니다.
처음에는 두 저장소에 운영 `main`을 준비하고 hosted 검증을 통과시킵니다.
백엔드 배포가 공통 스택을 준비한 뒤 프런트엔드도 동일한 스택을 사용합니다.
각 배포는 해당 저장소의 검증된 SHA만 변경하며 상대 저장소는 마지막 정상
배포 버전을 유지합니다. 첫 배포만 상대 `main`의 테스트/빌드 성공을 확인합니다.

공통 인증 전환을 준비하는 릴리스는 기존 `EDITOR_AUTH_MODE=zoj`에서도
동작합니다. Core 인증·메일과 계정 연결을 확인한 뒤에만 운영 설정을
`EDITOR_AUTH_MODE=sso`로 변경합니다. 서버 설정은 `deploy/.env.example`과
[공통 로그인](../docs/shared-login.md)을 참고하세요.

로그인과 인증 메일은 ZOJ 공통 인증 API를 사용합니다.
`EDITOR_AUTH_API_URL`과 별도 `EDITOR_AUTH_BRIDGE_SECRET`을 양쪽 서버에
설정하세요. 내부 HTTPS 연결은 `EDITOR_AUTH_CA_FILE`로 공개 CA 인증서를
검증합니다. SMTP 비밀번호를 Editor에 복사하지 않습니다. ZOJ 메일 작업자는
기존 설정을 유지합니다. [공통 로그인](../docs/shared-login.md)을 확인하세요.
배포는 중앙 인증 API의 서명·TLS·호환성을 먼저 확인합니다. 기존 API는
새 버전의 상태 확인과 트래픽 전환 중에도 계속 실행합니다. ZOJ 인증 API를
먼저 배포해야 합니다.

통합 관리자에서 Editor 통계와 작업 내역을 조회하려면 `EDITOR_CORE_ADMIN_TOKEN`을
Admin의 Editor 전용 키와 일치시킵니다. 공통 Judge로 옮길 때는 기존 실행과
결과 반영을 마무리하고 `EDITOR_CORE_JUDGE_API_URL`과 `EDITOR_CORE_JUDGE_TOKEN`을
설정합니다. API 주소는 HTTPS의 `/api`까지 포함합니다. 사설 CA로 서명한
인증서를 쓰면 `/srv/zoj-editor/certs/core-judge-ca.crt`에 공개 CA 인증서를
넣고 `EDITOR_CORE_JUDGE_CA_FILE=/certs/core-judge-ca.crt`로 지정합니다.
API와 워커는 `/certs`를 읽기 전용으로 읽고 HTTPS 서버 이름이나 IP를 검증합니다.
이 설정을 비우면 기본 신뢰 저장소를 사용합니다. 기존 로그인 방식과
대회 문제 전달에 쓰는 `EDITOR_ZOJ_API_URL`은 각각 별도로 관리합니다.

### Core 연결 설정과 로그인 전환

Editor 백엔드 저장소의 GitHub `production` 환경에 `EDITOR_SSO_CLIENT_SECRET`과
`EDITOR_CORE_ADMIN_TOKEN`을 **Secrets**로 등록합니다. 아직 공개 DNS를 쓰지 않는
편집 서버에서는 필요할 때만 `EDITOR_SSO_HOST_IP`를 **Variables**에 지정합니다.
앱은 연결 주소가 달라져도 `https://sso.zoj.kr`로 요청하고 이 이름의 인증서를
검증합니다. 고정 주소가 필요 없으면 변수 값을 비웁니다.

1. `main`의 **Stage Editor Core settings**에서 `stage`를 선택합니다. 기존 배포
   잠금으로 `editor.env`와 이전 설정을 모드 `600`으로 저장합니다. 이미 SSO를
   쓰는 설정은 이 단계에서 변경하지 않습니다.
2. **Editor Backend CI**를 `main`에서 실행합니다. 기존 인증 방식으로 새
   API와 워커가 올라온 상태에서 Editor 관리자 통계와 기존 로그인·실행을
   확인합니다. SSO 호스트 설정은 API·워커에만 전달됩니다.
3. 계정 이전, 세션·메일 전환, Editor에서 SSO로의 HTTPS와 인증서 확인이 끝나면
   다음 배포를 조정하는 중에 `prepare-sso`를 실행하고 같은 브랜치에서 **Editor
   Backend CI**를 실행합니다. 후보의 인증 사전 점검 또는 경로 확인이 실패하면
   이전 실행 슬롯을 복구합니다. 이때 `prepare-legacy`도 실행하여 이후 배포가
   기존 로그인 모드로 시작하도록 되돌립니다.
4. 활성화 뒤 되돌리려면 다음 배포를 조정하는 중에 `prepare-legacy`를 실행하고,
   되돌릴 기존 슬롯이 남아 있으면 **Roll back Editor release**를 실행합니다.
   이후 해당 슬롯의 `/api/health`, 기존 로그인 및 워커 활동을 확인합니다.
   정상 기존 슬롯이 없다면 **Editor Backend CI**로 기존 인증 모드를 배포합니다.

설정 워크플로에서는 실행 중인 컨테이너를 변경하지 않습니다. 준비 모드 설정과
대응 배포 사이에는 다른 Editor 배포가 시작되지 않도록 순서를 맞춥니다.

### Core Judge 전환

1. Editor 백엔드에 사설 CA를 지원하는 버전을 먼저 배포합니다. 이때는 기존
   채점 경로를 계속 사용합니다.
2. GitHub `production` 환경에 Editor 전용 `EDITOR_CORE_JUDGE_TOKEN`을 Secret으로,
   사설 HTTPS API 주소 `EDITOR_CORE_JUDGE_API_URL`과 공개 CA 인증서 PEM 전체
   `EDITOR_CORE_JUDGE_CA_PEM`을 Variables로 등록합니다.
3. **Stage Editor Core settings**의 `preflight-judge`로 현재 API 이미지와
   Editor의 Docker 네트워크에서 TLS와 에이전트를 확인합니다. `stage-judge`는
   배포 잠금 아래 같은 점검을 거쳐 다음 배포용 환경과 공개 CA를 준비합니다.
4. **Editor Backend CI**를 `main`에서 실행합니다. 후보 API의 실행 사전 점검을
   거쳐 기존 워커의 작업이 끝난 뒤 전환합니다. **Stage Editor Core settings**의
   `verify-judge`로 임시 계정과 문제를 만들어 물리 채점과 Core 기록을 확인합니다.
5. 기존 채점 경로로 돌아가려면 `prepare-legacy-judge`를 먼저 실행합니다.
   직전 정상 슬롯이 남아 있으면 **Roll back Editor release**를 실행합니다.
   그 슬롯이 이미 교체되었으면 **Editor Backend CI**로 다시 배포합니다.

## 격리 실행 검증 재사용

Editor Backend CI는 매번 일반 테스트, 마이그레이션 검사, API 이미지 빌드,
게이트웨이 전환·복구 테스트를 실행합니다. 대회 출처 등 공개 요청, 작업 이력,
알림, 메일 문구 및 문서처럼 `deploy/sandbox_ci_policy.py`에서 지정한 파일만
바뀌었을 때는 최근 7일 이내의 전체 격리 검증 결과를 재사용할 수 있습니다.

기준은 같은 저장소에서 성공한 최근 20건의 main 실행 중 현재 커밋의 조상이며
이미지 빌드와 디스크 검사, 격리 테스트, 동시 작업 테스트까지 실제 통과한 실행입니다.
검증을 재사용한 실행은 새 기준이 되지 않습니다. 실행 코드, 의존성, 테스트 명령
또는 목록 밖의 파일이 바뀌거나 이력 확인에 실패하면 전체 검증을 실행합니다.
워크플로 실행 요약에서 사용한 검증 링크를 확인할 수 있습니다.
**Run workflow**로 수동 실행하면 항상 전체 검증을 거칩니다.

## Blue/green 배포와 복구

양쪽 저장소의 배포와 정기 백업은 같은
`/srv/zoj-editor/config/deploy.lock`을 사용합니다. 배포 이벤트의 정확한
테스트 완료 SHA만 변경하고, 상대 저장소는 `release.env`의 마지막 정상
SHA를 유지합니다. 최신 `main`보다 오래된 이벤트는 건너뜁니다. 프런트엔드
배포도 운영 백엔드 SHA의 공통 `deploy-main.sh`로 위임합니다.

- `db`와 `/srv/zoj-editor/data`는 두 슬롯이 공유합니다.
- `api-blue/green`, `frontend-blue/green`은 호스트 포트를 열지 않습니다.
- 게이트웨이 설정은 배포 환경에서 읽습니다. 공유 로그인 구성 시
  `EDITOR_AUTH_API_URL`, `EDITOR_ZOJ_API_URL`, `EDITOR_BIND_ADDRESS`,
  `EDITOR_INGRESS_CIDR`를 지정합니다.
- API/화면 후보의 DB·인증·실행 노드·정확한 릴리스 SHA를 확인한 뒤
  `traffic/active.conf`를 원자적으로 교체하고 두 Nginx를 reload합니다.
  두 경로에서 모두 후보 SHA를 반환해야 성공합니다.
- 공개 사이트가 점검 화면을 제공하는 동안에는 양쪽 저장소의 GitHub
  `production` 환경에 `EDITOR_DEPLOY_PUBLIC_ORIGIN`을 지정해
  러너에서 접근 가능한 실제 Editor 게이트웨이의 응답을 검증합니다.
  점검 종료 후 변수를 비우면 공개 HTTPS에서 확인합니다.
- 트래픽 파일과 게이트웨이 템플릿은 **디렉터리**로 마운트합니다. Git
  checkout이나 원자적 파일 교체 때문에 이전 inode를 계속 읽지 않습니다.
  설정 변경도 스냅샷·재렌더·검사·reload하며 실패하면 원래 파일을 복구합니다.
- 이전 슬롯은 계속 실행합니다. 이전 Nginx 연결이 모두 끝나기 전에는 그
  슬롯을 다음 후보로 재생성하지 않습니다. `/assets/`의 404만 이전 화면
  슬롯으로 fallback하므로 기존 탭의 이전 JS 청크도 한 릴리스 동안 유지합니다.

워커 슬롯은 화면/API 색상과 독립적으로 선택합니다. 화면만 배포하면
워커는 재시작하거나 drain하지 않습니다. 백엔드 배포는 새 워커를 paused
상태로 준비하고, 기존 작업·폴더 내보내기·메일 전송의 완료를 기다립니다.
이전 워커를 완전히 멈춘 뒤, 새 경로의 상태 검증에 성공하면 새 워커를
`SIGUSR2`로 활성화합니다. 큐나 작업 상태를 재설정하지 않습니다.
`SIGUSR1`은 drain, `SIGUSR2`는 재개이며, `/tmp/editor-worker-ready`와
`/tmp/editor-worker-drained`가 상태를 나타냅니다. 활성화 토큰은 컨테이너
재시작에도 유지됩니다. 수동으로 활성 워커를 **재생성**한 경우 새 컨테이너는
paused이므로 경로·다른 워커 중지 여부를 확인한 뒤 `SIGUSR2`가 필요합니다.

공유 DB의 현재 revision이 같으면 마이그레이션을 실행하지 않습니다.
새 revision은 `app/deployment.py`에 정확한 파일 SHA256과 함께 온라인
호환성이 검토된 경우에만 적용합니다. 기존 API·워커와 호환되는 additive
변경만 허용하며, 변경 전에 private `pg_dump`를 남깁니다. 파괴적 변경은
별도 점검 시간 배포가 필요합니다. 자동 DB downgrade나 백업 덮어쓰기는
하지 않습니다. 스키마가 이전 이미지와 다르면 수동 rollback도 거부합니다.

경로·워커 활성화 검증에 실패하면 원래 게이트웨이 설정·경로·두 릴리스
메타데이터·소스 checkout을 복원합니다. 활성 후보 작업은 먼저 끝내고
이전 워커를 재개합니다. 복구 자체가 실패하면 `config/recovery-required`로
이후 배포를 막습니다. 파일을 지우기 전에 실제 경로, DB 호환성, 양쪽 워커와
작업을 확인하고 하나의 소비자만 동작하도록 운영자가 복구해야 합니다.
구버전 워커의 drain 시간 초과도 실행 중 작업을 강제로 중단하지 않습니다.
안전하게 완료될 때까지 다시 기다린 뒤 재시작하며, 완료할 수 없으면 복구
표시를 남깁니다.

`release.env`는 기존 이미지 키를 유지하고 활성 슬롯·워커·두 색상의 이미지와
스키마 revision을 추가합니다. `release.previous.env`는 이전 정상 릴리스입니다.
GitHub Actions의 **Roll back Editor release** 수동 작업이나 다음 명령으로
두 정상 blue/green 슬롯 사이를 되돌립니다. 재실행하면 직전
버전으로 다시 전환할 수 있습니다. 보관된 이미지와 컨테이너를 삭제하지 마세요.
GitHub에 접속할 수 없어도 로컬 메타데이터로 복구합니다.

```sh
bash deploy/rollback.sh

docker compose --project-name zoj-editor \
  --env-file /srv/zoj-editor/config/editor.env \
  --env-file /srv/zoj-editor/config/release.env -f deploy/compose.yaml ps
```

최초 전환은 기존 정상 배포가 필요합니다. 먼저 `/healthz`, `/release.txt`,
`EDITOR_API_UPSTREAM`을 지원하는 테스트 완료 프런트엔드를 기존 배포 방식으로
배포하고, 그 SHA를 유지한 채 백엔드를 blue/green으로 전환합니다. 기존 API는
계속 실행하며 게이트웨이의 포트 소유권을 옮기는 첫 1회에만 짧은 재생성이
있습니다. 이 단계 실패 시 저장된 `config/legacy` Compose와 정확한 구버전
이미지로 복원합니다. 첫 성공 후의 수동 rollback은 정상 blue/green 슬롯이
두 개 생긴 다음 사용합니다. 기존 `api` 컨테이너는 이 전환 동안
복구용으로 유지하며, 두 blue/green 릴리스와 수동 복구 검증이 끝난 뒤에만
중지할 수 있습니다. 실행 중인 작업이 있는 워커를 정리하지 않습니다.

설치된 `/usr/local/lib/zoj-editor-backup/editor_backup.py`도 첫 전환 전에
고정된 관리 경로에서 원자적으로 갱신합니다. 백업·장애 점검·채점 점검 도구는
`release.env`의 활성 API/워커를 선택하며 기존 단일 서비스도 지원합니다.

로컬 검증은 `pytest -q tests/test_deployment.py tests/test_worker.py`와
`pytest -q tests/test_access_mail.py tests/test_backup.py`이며, 실제 Nginx·Docker 검증은
`bash deploy/tests/blue-green-smoke.sh`입니다. 스모크는 별도 프로젝트·격리된
네트워크에서 ACL·TLS·후보 SHA·상태 실패 복구·연속 HTTP·오래 걸리는 응답의
완료·이전 청크 fallback을 검사하고 리소스를 제거합니다.

기존 ZOJ 서버에 이 구성을 적용하지 않습니다. 새 Linux VM에 두 저장소를
아래 디렉터리명으로 배치하고 Docker Compose를 설치합니다.

```text
/srv/editor-source/editor_backend_v1
/srv/editor-source/editor_frontend_v1
```

## 서버 준비

이 Compose는 기존 Editor 서버의 blue/green 전환과 이후 배포용입니다.
새 서버는 DB·데이터·TLS·비공개 환경과 기존 정상 릴리스 메타데이터를 먼저
준비한 뒤 위 최초 전환 절차를 따릅니다. `.env.example`을 참고하여 설정을
Git 밖 `/srv/zoj-editor/config/editor.env`에 mode 600으로 보관합니다.
DB 비밀번호와 세션 키는 무작위 값이어야 하며 중앙 인증 연결 키·CA 파일이
필요합니다. 프록시 외 주소에서 8090에 접근하지 못하도록 호스트 방화벽도
유지합니다. `EDITOR_INGRESS_CIDR`은 신뢰 프록시의 정확한 주소 범위이며
운영 게이트웨이에 `0.0.0.0/0`을 지정하지 않습니다.

## 실행 자원과 데이터

한 테스트 실행은 CPU 1개와 별도 메모리/프로세스/출력/경과 시간 한도를
사용합니다. 워커 동시 작업 기본값은 8개이며, 동시 실행과 메모리 예약을 별도로 제한합니다.
Docker 소켓은 호스트 제어 권한이 있으므로 전용 준비 컨트롤러에만 연결합니다.
컨테이너는 호스트 커널을 공유합니다.

업로드한 코드는 UID 1000에서 실행되며 네트워크, 호스트 파일 바인딩,
원본 수정 권한이 없습니다. 감독 프로세스가 원본 출력과 자원 계측을
수집합니다. 모든 임시 컨테이너와 익명 작업 볼륨은 실행 종료 후 제거합니다.
프로그램이 stdout을 작성해 감독 기록을 덮어쓸 수 없습니다. CPU 시간과
최대 메모리는 네이티브 런처가 프로그램과 자식 프로세스에서 수집하며,
Python 감독 프로세스의 시작 메모리를 포함하지 않습니다.

기본 파일 제한은 파일당 128MiB, 실행 입력·소스·리소스 합계 512MiB,
생성기 출력 128MiB, 프로젝트 blob 8GiB입니다.
ZIP 업로드는 기본 2GiB, 압축 해제 합계는 16GiB입니다.
가져오는 ZIP은 임시 디스크에 저장하고 가져오기 종료 시 제거합니다.
`EDITOR_MAX_ARCHIVE_BYTES`로 ZIP 상한을 조정할 수 있습니다. 값을 변경할
때는 외부 프록시와 프런트엔드의 `client_max_body_size`도 함께 맞춥니다.
화면은 `/api/imports/limits`에서 현재 서버의 한도를 조회합니다.
DB에는 작업 사본·리비전·실행 기록, `/data`에는 원본과 출력 blob·패키지·PDF가
저장됩니다. API와 워커가 같은 `/data`를 사용합니다.

실행 이미지나 컴파일 설정을 변경하면 `EDITOR_RUNTIME_REVISION`을 올리고
API/워커를 재생성합니다. 동일 자료의 이전 환경 검증 결과는 재사용되지
않습니다. 실행 결과에 당시 런타임 이미지 ID를 보관합니다.

## 업데이트와 복구

Editor 전용 300 GiB 디스크의 정기 백업·암호화·보관 정책·실제 복구 검사는
[자동 백업 운영 안내](../docs/backups.md)를 따릅니다. 설치는
`deploy/backup/install.sh`로 진행하며, 저장된 미커밋 작업 사본도 포함합니다.
백업의 보관·복구 검증도 배포와 별도로 유지합니다.

업데이트는 검증된 `main` 워크플로를 사용합니다. 수동 `compose stop api
worker`나 공통 스택의 일괄 재생성은 blue/green 배포 경로를 우회하므로 사용하지
않습니다. 백업은 DB와 `/data`를 함께 보관해야 하며 DB만 복원하면 파일 참조가
끊어집니다. 자동 백업은 동일한 DB 스냅샷과 파일 참조 검증을 사용합니다.

백업 파일에는 비공개 문제·해설·테스트가 있으므로 접근을 제한합니다.
현재 문제 휴지통은 복구 가능한 soft delete입니다. 리비전과 검증 기록은
자동으로 지우지 않습니다. 디스크 사용량은 운영 서버에서 관리합니다.


## 준비 작업과 채점 분리

운영 워커는 `EDITOR_EXECUTION_TRANSPORT=agent`를 유지합니다. 작업 종류는 서버에서
지정합니다. Main 정답 생성과 실제 풀이 검증, 스트레스 기준·후보 풀이와 반례 축소,
시간·메모리 판정, 인터랙티브 실행은 공용 채점기에 맡깁니다. 스트레스 입력의 생성과
유효성 검사는 에디터의 다른 준비 작업과 같은 경로를 사용합니다.

전용 컨트롤러는 네트워크가 없으며 에디터 저장소나 DB 자격 증명을 받지 않습니다.
일반 워커에 읽기 전용으로 마운트한 전용 볼륨의 유닉스 소켓으로 요청합니다.
API에는 이 소켓도 연결하지 않습니다. 컴파일과 사용자 코드 실행은 매번 독립된
컨테이너와 전용 TaskFS에서 수행합니다. 이미지·카탈로그·도구 설정·파일이 같은
성공한 빌드와 패키지 환경 조회만 메모리에 최대 128개, 합계 256MiB까지 보관합니다.
컨트롤러가 재시작되면 캐시는 비워집니다. 이 캐시는 실제 풀이 판정을 재사용하지 않습니다.

배포 전에 운영과 같은 런타임과 렌더러, 해당 버전의 TaskFS 헬퍼와 검증된 API 이미지를
준비합니다. 기동 시 고정한 TaskFS 이미지가 네트워크 없이 `/dev/loop-control`만
전달받아 빈 루프 장치를 슬롯 수보다 두 개 더 확보합니다. 기존 연결은 건드리지
않습니다. 이 준비에 실패하면 작업을 받지 않습니다.

전용 Compose 프로젝트의 환경 파일에 아래 설정을 저장합니다.

- `PREPARATION_IMAGE`, `PREPARATION_RUNNER`, `PREPARATION_RENDERER`, `PREPARATION_HELPER`에는 각 이미지 ID를 지정합니다.
- `DOCKER_GID`는 호스트 Docker 소켓의 그룹 번호입니다.
- `PREPARATION_SLOTS`로 동시 실행 수를 1~64개로 제한합니다. 기본값은 4입니다.
- `PREPARATION_BUILD_SLOTS`는 이 중 컴파일에 쓸 수 있는 슬롯 수입니다. 기본값은 1이며, 최대 8개입니다. 동일한 빌드는 한 번만 수행합니다.
- `PREPARATION_MEMORY_MIB`는 준비 작업 전체의 메모리 예약 상한입니다. 기본값은 8192이며, 최대 65536입니다. 큰 파일은 예약량에 따라 동시 실행 수가 줄어듭니다. 일반 워커의 전송 버퍼와 실제 채점의 한도는 별도로 관리합니다.
- `PREPARATION_CONTROLLER_MEMORY`와 `PREPARATION_CONTROLLER_CPUS`는 준비 컨트롤러 컨테이너 자체의 상한입니다. 기본값은 6g와 2입니다.

`docker compose -f deploy/compose.preparation.yaml up -d --pull never --wait`로 컨트롤러를 먼저 시작합니다.
배포 조정기는 설치된 컨트롤러의 정상 상태를 확인하고 API와 워커에 준비 작업 분리를 적용합니다.
대기 중인 새 워커도 소켓과 이미지 리비전을 확인한 뒤 작업을 받습니다. 장애 발생 시
준비 작업을 공용 큐에 다시 보내지 않습니다. 재배포할 때도 컨트롤러와 작업 중인 워커를
동시에 교체하지 말고 먼저 실행 중인 작업이 끝났는지 확인합니다. 컨트롤러의 상태 볼륨은
잔여 작업 공간 복구에 필요합니다. 이미지 또는 도구 정책이 바뀌면 컨트롤러도 갱신합니다.

## Paired frontend and backend releases

For a coordinated release, run Editor Frontend CI manually on its current
`main` SHA. Manual frontend runs perform all build, test and container checks
without deploying. After that run succeeds, dispatch Editor Backend CI on
`main` with its exact `frontend_sha` and `frontend_ci_run`.

The backend workflow verifies the frontend repository, workflow, branch,
commit and successful build, then runs its complete backend checks. The
coordinator selects both tested commits in one cutover, retaining the normal
deployment lock, connection drain, worker handoff, health checks and rollback.
If either main branch has moved, the superseded release is skipped. Ordinary
push deployments continue to update one component at a time.

### 공용 준비 풀과 작업 대기열

일반 작업과 수집 검증은 동일한 정규 워커와 같은 소켓을 쓴다. 수집 검증은
일반 작업이 대기 중이면 뒤로 밀린다. 같은 우선순위의 작업은 실행 슬롯이
적은 계정부터 배정한다. 사용자당 대기열 한도는 1,000건이다. 실행 중인
작업은 대기 건수에 포함하지 않는다. `EDITOR_WORKER_CONCURRENCY`가 작업
수를, `EDITOR_PREPARATION_PER_JOB`이 작업 하나의 자료 준비 병렬도를 정한다.
CPU와 I/O 부하가 지속되거나 가용 메모리 8GiB, 저장 공간 12GiB를 확보할 수 없으면
새 작업의 배정을 늦춘다. 준비 슬롯을 늘려도 풀이별 채점 자원 제한은 유지된다.

전용 디스크를 사용하는 서버는 마운트되지 않은 전용 ext4 파일시스템 UUID를
`PREPARATION_POOL_UUID`로 지정한다. 다른 서비스가 사용 중인 파일시스템은
지정하지 않는다. `compose.preparation.yaml`과 `compose.preparation.disk.yaml`을
순서대로 병합한다. 컨트롤러와 각 격리 헬퍼가 같은 영속 볼륨을 검증한다.
공유 SSD에서는 작업을 시작할 때마다 슬롯당 7GiB를 계산하고 복구용 2GiB를
포함해 12GiB를 남긴다. 실제 남은 공간에 따라 동시 배정 수를 줄이며
설정된 최대 슬롯 수는 바꾸지 않는다. 기존 풀에 남은 작업이 없고
워커가 배정을 중단한 상태에서만 교체한다. 컨트롤러 교체 후 백엔드 배포 시
실제 컨트롤러의 준비·빌드 슬롯을 읽어 API와 워커에 공통 적용한다.

### 작업 SSD 전환

운영체제, 데이터베이스와 도구 이미지는 시스템 디스크에 유지한다.
준비 풀 SSD의 별도 `editor-data`에 활성 자료를 복사하고 SHA-256과
수정 시각을 검증한다. 복사 대상에서 임시 작업, imports, 보관 볼륨과
잠금 디렉터리를 제외한다. `.workspace-uuid`에는 준비 풀 UUID를 기록한다.
호스트의 `config/workspace.pending`에 같은 UUID를 기록하면 다음 정상
백엔드 배포에서 작업을 비우고 쓰기를 중지한 후 양쪽 트리를 다시 대조한다.
전환 시 `config/workspace.uuid`로 이름을 바꾼다. 이후 배포와 백업은
이 표식을 기준으로 작업 SSD를 사용한다. 전환 후 복구 시에도 표식을
유지하고 같은 SSD를 연결한다. 백업 확인 전에는 기존 자료를 보존한다.

### 에디터 자료 장기 보관

신규 디스크를 연결하기 전에는 이동하지 않는다. `python -m app.archive`는
워커에서 실행하는 읽기 전용 예상치 조회 명령이다. 최근에 수정한 프로젝트,
작업 사본, 대기·실행 중인 작업과 최근 실행한 프로젝트의 자료는 보존한다.
같은 SHA-256을 공유하는 프로젝트 중 하나라도 활성 상태면 해당 파일은 남긴다.
기본 유휴 기간은 30일이고 `EDITOR_ARCHIVE_IDLE_DAYS`로 변경할 수 있다.

1. 빈 ext4 전용 디스크의 UUID를 확인하고 아래 명령으로 외부 볼륨을 만든다.
   기존 작업·백업 디스크와 분리하고 Docker의 데이터 경로는
   `/var/lib/docker`를 사용한다.
   ```sh
   docker volume create --driver local --label zoj.editor.archive="$UUID" \
     --opt type=ext4 --opt device="/dev/disk/by-uuid/$UUID" \
     --opt o=rw,nosuid,nodev,noexec,noatime zoj-editor-archive
   ```
2. 백엔드를 배포하면 `compose.archive.yaml`이 병합된다. Docker가 볼륨을
   직접 마운트한다. API는 읽기 전용이며 워커만 보관본을 쓴다. 배포된
   백업 도구의 보관 지원과 `python -m app.archive` 예상치를 확인한다.
3. 호스트에서 `sudo python3 deploy/enable-archive.py <UUID>`를 한 번 실행한다.
   이 도구는 파일시스템을 생성하지 않는다. API와 워커에서
   `python -c 'from app.archive import archive_root, get_settings; print(archive_root(get_settings().data_dir))'`
   결과가 `/data/archive`인지 확인하고 백업과 복원 점검 결과를 확인한다.
   보관을 시작하면 이전의 보관 미지원 버전으로 되돌리기 전에 전체 복원이 필요하다.

### HDD에 문제 자료와 캐시를 함께 저장하는 구성

에디터의 작업용 SSD에는 실행과 컴파일용 임시 파일, 마운트 식별자와 잠금 파일을 둔다.
저장 전환 시 작업을 비우고 쓰기를 멈춘 뒤 원본·패키지·렌더링 결과를
`/data/archive/active` 아래에 복사하고 길이와 SHA-256을 검증한다. 번들과
인덱스는 `/data/archive/judge-cache`로 함께 옮기고 인덱스의 저장 위치를
`hdd`로 바꾼다. SSD의 `/data/.hdd-store`에 HDD의 `.editor-volume`과 같은
UUID를 기록한 뒤 API와 워커를 시작한다. 백업 복원 시에도 두 표식을 유지한다.
이 구성을 지원하지 않는 릴리스로 전환하면 새 자료를 읽을 수 없다.

HDD 저장 상한은 850GiB이며 실제 가용 공간도 50GiB 이상 남긴다. 파일시스템
메타데이터와 예약 블록을 반영해 먼저 도달하는 한도에서 쓰기를 제한한다.
압축과 복원은 작업 중에만 여유 공간을 빌린다. 복사본을 검증하고 디스크에
기록한 다음 원본을 해제한다. 백업 중에는 스냅샷이 끝난 뒤 중복을 정리한다.
공간이 모자라면 요청한 파일과 실행·대기·열람·전송 중인 자료를 보호하고
오래 사용하지 않은 다른 파일을 압축한다. 실제로 반환된 공간이 부족하면
기존 파일을 유지하고 HTTP 507을 반환한다. 30일 이상 쓰지 않은 자료는
같은 HDD에서 압축한다. 패키지 ZIP과 압축해도 작아지지 않는 파일은 그대로 둔다.
번들, 임시 전달 파일과 인덱스는 HDD에만 저장하며 SSD로 승격하지 않는다.

### SSD와 HDD를 함께 사용하는 이전 구성

활성 파일 한도는 `EDITOR_ACTIVE_FILE_LIMIT_BYTES`로 설정한다. 기본값은
200GiB다. 워커가 1분마다 사용량을 점검한다. 원본 파일, 패키지, 렌더링 결과의
실제 할당 블록을 집계하며 공유 파일은 한 번만 센다. 작업용 임시 파일과 격리
공간은 제외한다. 초과하면 최근 열람·편집·실행 시각이 가장 오래된 문제부터
문제 단위로 보관하고, 한도 이하가 되면 멈춘다. 열람 기록은 분 단위로 갱신한다.
대기·실행 중인 문제와 최근 5분 내 사용한 문제 또는 파일은 보호한다.
공유 파일은 마지막으로 사용하는 문제의 순서를 따른다. 백업이나 실행 중인
작업 때문에 한도 초과가 계속되면 경고를 남기고 다음 점검 때 다시 시도한다.

매일 30일 이상 사용하지 않은 파일과 렌더링 결과를 gzip으로 압축한다. 이미 압축된 패키지 ZIP은
바이트를 그대로 보관한다. 저장과 복원 시 SHA-256을 확인하고 원자적으로
교체한다. 자동 검수 보고서는 입력당 처음 256바이트와 Validator 소스의
처음 256KiB(크기 확인용 1바이트 추가)까지만 직접 읽고 SSD에 복원하지 않는다.
다운로드나 실행에 필요한 파일은 첫 사용 시 SSD에 복원한다. 보관본은 남아 있고
오래 쓰지 않은 복원 파일은 다음 정리 때 다시 비운다. 보관 디스크를 제거할 때는
먼저 용량과 백업을 확인하고 전부 복원해야 한다. 마커만 삭제하면 안 된다.

Restic은 데이터 디렉터리와 외부 보관 볼륨을 함께 백업한다. 백업 중에는
파일을 이동하지 않는다. 복원 점검은 백업 디스크의 `restore-drills`에서
수행한다. 백업 디스크에는 저장소와 복원본 한 벌이 들어갈 여유가 필요하다.

## 에디터 전용 채점 캐시

에디터에서 문제를 검증할 때 사용하는 입력, 정답, 검사기 소스와 실행 자료는
에디터가 묶어서 채점기에 직접 제공합니다. 같은 파일 구성의 번들은 프로젝트와
풀이가 달라도 한 벌만 저장합니다. 풀이 소스와 작업 정보는 배정을 위해 코어로
보내고, 공용 표준 검사기는 코어에서 컴파일한 결과를 재사용합니다.
도구 실행과 스트레스 테스트의 임시 ZIP은 작업 완료 또는 취소 확인 후 삭제합니다.

- 기본값은 `EDITOR_JUDGE_CACHE_ENABLED=false`입니다. 운영 백엔드 배포 시
  같은 이름의 저장소 변수를 `true` 또는 `false`로 설정하면 배포 잠금 안에서
  기존 설정을 백업하고 변경합니다. 비워 두면 기존 설정을 유지합니다.
  활성화하려면 에디터 아카이브 볼륨과 코어 채점 설정이 필요합니다. 코어에
  `JUDGE_EDITOR_CACHE_ORIGIN`을 에디터 내부 HTTPS 주소로 지정합니다.
  주소에는 경로를 넣지 않습니다. `EDITOR_CORE_JUDGE_TOKEN`은 코어의
  `JUDGE_CLIENT_SECRETS` 중 editor 값과 일치해야 합니다.
- 채점기 0.7.4 이상에서 에디터 내부 TLS 인증서를 신뢰하는지 확인합니다.
  연결 풀을 쓰면 기존 `JUDGE_OBJECT_HTTP_ALLOWED_ORIGINS`에 에디터 내부
  주소를 추가합니다. 외부 게이트웨이는 다운로드 경로에 404를 반환해야 합니다.
- 코어, 채점기, 에디터 API와 워커의 호환 버전을 먼저 준비하고 에디터 API와
  워커에서 함께 `EDITOR_JUDGE_CACHE_ENABLED=true`로 전환합니다. 예제 문제를
  두 번 검증해 관리자 채점 캐시의 에디터 전용 목록에서 같은 번들이 재사용되는지,
  공용 캐시에는 에디터 번들이 추가되지 않는지 확인합니다.
- 되돌릴 때는 에디터 워커의 새 작업 접수를 멈추고 대기 및 실행 중인 작업이
  모두 끝난 뒤 에디터 설정을 끕니다. 코어의 주소 설정은 마지막에 제거합니다.
  코어에 있던 이전 번들은 기존 용량 관리 정책에 맡깁니다.

아래 SSD 캐시와 자동 이동 정책은 HDD 전환 전 구성에만 적용한다. 전환 후에는 HDD 한도만 적용한다.

| 저장 위치 | 기본 한도 | 설정 |
| --- | --- | --- |
| `/data/judge-cache` | SSD 8 GiB | `EDITOR_JUDGE_CACHE_SSD_BYTES` |
| `/data/archive/judge-cache` | HDD 64 GiB | `EDITOR_JUDGE_CACHE_HDD_BYTES` |

SSD 사용량에는 도구 실행 임시 파일도 포함됩니다. HDD는 기존 에디터 아카이브
마운트의 식별자를 검증한 경우에만 사용합니다. HDD 한도를 0으로 설정하면
신규 번들을 SSD에만 보관합니다. 각 볼륨에 12 GiB의 여유 공간을 남깁니다.
마지막 사용 후 24시간이 지나면 HDD로 이동하고, 30일이 지나면 삭제합니다.
저장 공간이 부족하면 사용 중인 번들을 제외하고 오래된 순서로 먼저 정리합니다.
작업 종료를 확인하지 못한 경우 작업 제한 시간에 1시간을 더한 뒤 보호를 해제합니다.
두 경로 모두 재생성할 수 있는 캐시만 담으며 정기 백업에서 제외합니다.
