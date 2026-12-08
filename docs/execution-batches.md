# Editor 도구 묶음과 검증 보조 경고

Core의 한 슬롯·한 임대 안에서 독립된 비채점 도구를 최대 4개 실행한다.
최대 3개 cohort가 동시에 배정될 수 있다. 10ms coalescing은 기존 `ordered_work` 호출자가 소유하며 별도 상주 스레드나
작업 큐를 만들지 않는다. 명시적으로 지정한 compile, generator, validator,
checker, render, package-build만 대상이다. 풀이 검증·stress 판정은 기존
native judge 경로와 시간·메모리 정책을 사용한다.

`editor-tool-batch-v1` capability가 있는 1슬롯 Agent만 배정받는다.
동일 runtime/catalog/profile/job_kind를 묶고 operation ID와 결과 순서를
엄격히 대조한다. 묶음 전체 검증 전에 개별 산출물을 호출자에게 반환하지 않는다.
개별 프로그램의 nonzero/제한 초과 결과는 그대로 유지한다.

프로그램/컴파일 캐시의 전역 락은 dict 조회·등록에만 사용한다. 소스별 RLock은
같은 소스의 중복 컴파일 1회를 보장하며 서로 다른 소스는 동시에 진행한다.
전체 policy/resource cache key는 유지하고 실패 결과는 캐시하지 않는다.
같은 key 락 대기도 취소를 확인하며 자기 재진입은 허용한다.

개별 파일 2000개·입력 512MiB·출력 설정을 줄이지 않는다. 묶음은 4개·파일
8000개·논리 입력 합계 512MiB·wire 768MiB이며 출력+artifact 예산 합계도
512MiB 이하다. Core가 광고한 실제 artifact/result 한도와 맞지 않으면 더
작은 묶음 또는 기존 단일 명령으로 보낸다. Core public metadata의
`kind_label`, `command_count`는 활성 assignment에서 가져오며 완료 후 원래
assignment 삭제 정책을 유지한다. 개별 child 진행률을 추정하지 않는다.

정답 생성은 `reference_output_batch=true` 및
`editor-reference-batch-v1` capability로 기존 native judge assignment에
동일 Main의 1~4개 case를 담는다. 컴파일을 공유하고 원래 case 순서·출력·
판정을 복원한다. 기존 단일 case 출력 128MiB를 유지하며 Agent가 N배 출력
보관 메모리를 예약한다. 정확히 `system_error` 및
`judge_message=reference_batch_capacity_unavailable`인 경우만 4→2→1로
나눈다. singleton은 batch 플래그 없이 기존 경로를 사용한다. 다른 실패나
잘린 출력은 분할로 성공 처리하지 않는다.

묶음 취소는 owner ID가 일치하는 cancelled/completed/failed 영수증으로 Core의
논리 권한 종료 또는 terminal 상태를 확인한다. 이는 원격 Agent 자식 프로세스의
실제 drain 완료 증거가 아니다. 자식 정리 책임은 Agent에 유지한다.
상태 불명일 때 로컬 ZIP·private intent를 보존하고 기존 workspace 복구 차단을
사용한다. 권한 영수증 확인 뒤 로컬 private 실행 자료만 정리한다.

`EDITOR_NONJUDGING_CONCURRENCY`는 새 설정이며 기본/최대 12다. 기존 운영의
`EDITOR_TEST_PARALLELISM=4`, `EDITOR_EXECUTION_CONCURRENCY=4` override를
바꾸지 않아도 capability가 있는 준비 작업에 적용한다. `prepare()`의 독립
case 요청만 12개 후보로 열며 전체 Pipeline.parallelism·stress·일반 검증·
judge_concurrency 3 및 compile 동시성은 그대로 유지한다.

prepare의 선택된 기존 input/answer blob을 내용 읽기 없이 stat한다. 64MiB를
넘거나 기존 hash의 크기를 확인하지 못하면 caller fanout은 최대 기존 4다.
새로 생성할 input/answer는 기존 128MiB 출력 상한으로 묶는다. consumer가
아직 저장하지 않은 raw future 결과를 두 작업에서 최대 약 6GiB로 추산한다.

프로세스 공용 8GiB Condition 예산은 Sandbox의 파일 읽기/base64 전에
`6×(입력+출력+artifact 상한)+64MiB`를 예약하고 결과 복원까지 유지한다.
reference도 새 blob·ZIP·결과 복제 전에 같은 예산을 사용한다. 큰 reference
묶음은 먼저 2/1개로 나누고, 예산 밖 대기는 취소 가능하며 실패 시 예약을
반환한다. 유효한 단일 요청의 추산이 예산보다 크면 독점 입장시켜 기존
file/output 한도를 보존한다. 이는 admission의 동시성 제한이며 실제 RSS나
운영체제 메모리 상한을 보장하는 기능이 아니다. 출력 상한이 큰 작업은
12개보다 적게 동시 입장할 수 있다. 실제 대표/대형 자료 RSS 검증이 필요하다.

검증 결과에는 `solution.verification_warnings` 배열이 추가된다.
`code`, 한국어 `message`와 다음 관측 수치를 제공한다. 경고는 PASS, 기대
판정, score 또는 실제 TL에 영향을 주지 않는다. 전체 선택 case 실행이
완료돼야 최종 집계하며, compile/index0 및 실행하지 않은 case는 세지 않는다.

- `near_time_limit`: 기대 AC scope에서 실제 AC의 CPU 여유가 150ms 이하.
  `case_count`, `minimum_remaining_ms`, `threshold_ms`를 제공한다.
  해당 case에는 `effective_time_limit_ms`, `time_limit_warning`도 보존한다.
- `boundary_tle`: 기대 TL에서 검출된 모든 TLE가 실제 CPU timeout 경계인 경우.
  final confirmation의 실제 CPU−TL 최솟값·최댓값을
  `actual_tle_overshoot_min_ms`/`actual_tle_overshoot_max_ms`로 보존한다.
  실제 raw에는 별도 1.10T hard-budget 필드가 없다. 그러므로
  `min(100ms, TL×10%)` 미만 초과는 경계 진단, 그 이상은 robust 관측으로
  분리하는 **비차단 진단 휴리스틱**이다. native hard budget이라고 주장하지 않는다.
  CPU timeout 증거 또는 재확인 CPU/box 동일성이 없으면 unknown으로 분류하고
  경계 경고를 확정하지 않는다. wall/watchdog도 경계라고 추정하지 않는다.
- `low_verdict_coverage`: 기존 expected matcher로 검출한 기대 오답 case 합집합이
  이번 검증 전체 고유 실행 case의 10% 미만. tag override scope만을 분모로
  쓰지 않는다. `detected_case_count`, `selected_case_count`,
  `observed_case_count`, `coverage_percent`, `threshold_percent`를 제공한다.
  TO는 모두 AC여도 허용하므로 기대 오답 검출을 요구하는 target에서 제외한다.
