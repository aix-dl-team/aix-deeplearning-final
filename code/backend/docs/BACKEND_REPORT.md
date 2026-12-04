# 예측 API 구현과 실제 검증 — Java / Spring Boot

2026-12-04 추가 장애 검증과 수정은 [장애 테스트 기록](FAILURE_TESTS.md), [트래픽·종료 대응](TRAFFIC_RESILIENCE.md)과 [최신 검증 요약](verification-summary.json)을 참고한다. 아래 응답 시간·화면·142/135개 테스트 수치는 2026-11-30 실행 기록이다.

## 블로그에 넣을 설명

실험에서 선정한 R1 모델을 다른 프로그램에서 사용할 수 있도록 PR 머지 확률 예측 API를 구현했다. Java/Spring Boot가 입력 검증·이전 PR 수 집계·결과 저장·오류 처리를 맡고, Python/FastAPI가 기존 피처 계산 함수와 XGBoost 모델을 실행한다. 피처 계산을 Java로 다시 작성하지 않고 `pr_features.build_features()`를 사용해 학습과 예측의 계산 규칙을 유지했다. 모델은 Python 서버 시작 시 한 번 로드한다. 모든 성공 요청의 원문 JSON·피처 17개·확률·모델 버전·시간을 H2에 저장한다. 선택 기능인 Redis 캐시는 같은 모델·피처의 확률을 잠시 재사용하며, Redis가 중단되면 모델을 직접 호출한다.

이 API는 주어진 PR의 머지 가능성을 추정한다. PR을 실제 저장소에 반영하거나 코드를 실행하는 기능은 없다. 예측 확률을 코드의 안전성이나 품질 점수로 해석하지 않는다.

서버 구조 한 줄: **클라이언트 → Spring Boot(검증·H2·Redis) → FastAPI(공통 피처 함수·R1 모델)**.

![구현한 서버 구조](architecture.png)

## 요청과 실제 응답

원본 예제는 [`example_request.json`](../../api/example_request.json)이다. 저장소 루트에서 아래 명령으로 재현한다.

```sh
curl -i http://127.0.0.1:8080/predict \
  -H 'Content-Type: application/json' \
  --data-binary @code/api/example_request.json
```

2026-11-30 13:32:01 KST의 실제 Swagger 요청은 HTTP 200이었다. 이 응답은 아래 캡처와 같은 요청이며 반복 측정 표와는 별개다.

```json
{
  "merge_probability": 0.9165,
  "model_version": "r1-xgb-20260331",
  "elapsed_ms": 3.771
}
```

```text
X-Cache: MISS
X-Processing-Time-Ms: 10.817
X-Request-ID: 0e1cc774-06b1-40fe-8deb-745cb0f4e426
```

`elapsed_ms`는 이번 피처 준비와 실제 추론 시간이다. HTTP·Redis·DB 시간은 제외한다. `X-Processing-Time-Ms`는 Java 서비스 시작부터 DB 커밋 뒤까지이며, 클라이언트의 HTTP 왕복 시간과도 범위가 다르다. HIT에서는 현재 피처 준비 시간만 반환하고 과거 요청의 시간을 재사용하지 않는다.

![Java API 실제 성공 응답](../../../assets/backend/java-predict.jpg)

2026-11-30 13:32:40 KST에 미지원 `agent="unknown"`을 보내 HTTP 422와 공통 오류 형식을 확인했다.

```json
{"error":{"code":"invalid_pr","message":"학습하지 않은 에이전트입니다: unknown"}}
```

![Java API 실제 422 응답](../../../assets/backend/java-error-422.jpg)

## 캐시와 실제 측정

캐시는 원문 JSON이 아니라 **실제로 계산한 피처의 해시와 모델 버전**으로 구분한다. 이전 PR 수나 모델 버전이 달라지면 키도 달라진다. Redis에는 확률 숫자만 TTL 기본 60초로 저장한다. TTL 확인 실험에서는 2초를 사용했다. HIT도 피처 준비·버전 확인을 위해 Python을 호출한다. MISS는 prepare와 infer라는 내부 HTTP 요청 두 번이 필요하다.

2026-11-30 15:13 KST 최종 전체 검증에서 각 모드별 워밍업 5회 뒤 같은 예제를 순차 30회 요청했다. 클라이언트 HTTP 왕복 시간에는 모델 통신·캐시·H2 저장·커밋이 포함된다. p95는 30개 관측값을 정렬한 29번째 값이다.

| 실행 모드 | HTTP 중앙값 | HTTP p95 | 30회 캐시 상태 |
| --- | ---: | ---: | --- |
| Redis 사용, 동일 예제 반복 | 2.385ms | 2.525ms | 모두 HIT |
| 캐시 사용 안 함 | 5.352ms | 6.671ms | 모두 BYPASS |

두 모드는 별도로 실행했다. 한 컴퓨터·루프백·단일 모델 워커·동일 예제의 관측 결과이며 부하 실험이 아니다. 적중률이 낮은 요청, 다른 하드웨어·네트워크, 동시에 몰리는 요청에서 같은 차이가 난다고 일반화하지 않는다. R1 자체 추론이 짧아 캐시가 항상 유리하다고 가정할 수 없고, 이번 도입의 목적에는 Redis 동작 학습이 포함된다. 기존 보고서의 4코어 가상 환경 3~7ms와 이전 Python+SQLite HTTP 실측은 이 표의 근거가 아니다.

## 검증한 동작

| 범위 | 실제 확인 |
| --- | --- |
| 원본 예제 | Java → Python → R1 확률 `0.9165`, 지정 모델 버전 |
| 저장 | 원문 JSON 보존, 피처 17개·NULL·결과·시간·캐시 상태 저장, 요청 ID로 조회 |
| 이전 PR 수 | 명시적 0 우선, 같은 PR 중복 제외, 미래/동일 시각 제외, 식별 불가 시 0 |
| 동시 요청 | 같은 저장소의 서로 다른 PR 6개를 동시 전송해 이전 수 `0,1,2,3,4,5` 확인 |
| 캐시 | MISS → HIT, TTL 만료 뒤 MISS, HIT도 새 요청 이력 생성 |
| Redis 장애 | 이 스택의 Redis를 중지해 BYPASS·정상 예측 확인, 재시작 후 MISS → HIT 복구 |
| 모델 서버 장애 | 이 스택의 모델을 중지해 500 `model_error`, 복구 후 실패 PR의 관측 이력 롤백 확인 |
| 입력 오류 | 400·422, 잘못된 JSON/타입/범위, commits 우선순위 |
| 내부 HTTP | 실제 로컬 가짜 서버로 timeout·400/422·409·500·잘못된 JSON·응답 버전 검사 |

최종 Java 테스트는 **142개**, 실패·오류·건너뜀 0개다. Python 테스트는 **135개** 통과했으며, 내부 모델 서버 테스트 58개, 실행 도구 안전 회귀 21개, 이전 Python+SQLite 초안 테스트 56개의 합이다. 모델 서버 테스트 다수는 가짜 모델로 입력·오류 계약을 검사하며, 실제 모델·CLI 및 Java 통신은 별도 실측으로 검증했다. 원본 데이터가 필요한 학습 피처 2,989개 대조와 모델 재학습은 이번에 수행하지 않았다. 기존 팀 실험의 AUC를 이 백엔드 테스트가 다시 평가한 것도 아니다. Python 테스트에 Starlette TestClient deprecation 경고 1건이 남으며 실패는 없다.

전체 재현 명령은 `./verify_project.sh`이며, [`scripts/verify_project.py`](../../../scripts/verify_project.py)가 테스트와 [`scripts/verify_stack.py`](../../../scripts/verify_stack.py)를 순서대로 실행한다. 15:13:50~15:14:18 KST 실행에서 전체 PASS를 얻었다. 원본 CLI는 제공 예제로 확인하고, 직접 Python API와 Java API는 6개 에이전트·NULL·커밋 fallback/우선순위·여러 커밋 등 10개 입력으로 확률·피처를 대조했다. 실제 모델 접근 로그에서도 MISS→HIT 두 요청에 prepare 2회·infer 1회가 남았다.

Java 테스트는 `src/test/java`, Python 테스트는 `tests/`에 있다. 원자료는 Git에서 제외한 다음 파일에 저장했다.

- `code/backend/artifacts/stack_verification.json`: TTL·장애·동시 요청·캐시 사용 측정
- `code/backend/artifacts/stack_no_cache.json`: 캐시 미사용 측정
- `code/backend/artifacts/project_verification.json`: 환경·최종 테스트·실제 통신·파일 해시
- `code/backend/artifacts/communication_trace.log`: 실제 Python prepare/infer HTTP 접근 로그
- [`verification-summary.json`](verification-summary.json): Git에 포함하는 최종 검증 요약
- `code/backend/build/test-results/test/TEST-*.xml`: Java 테스트 결과

## 최종 점검에서 보완한 경계

- Java HTTP 제한 시간을 응답 본문 수신 완료까지 적용했다. 헤더만 먼저 도착하고 본문이 멈춰도 deadline 뒤 실패 처리하며 요청 대기를 취소한다. Python에서 이미 시작한 계산까지 중단시키는 분산 취소 계약은 아니다.
- 고립 UTF-16 surrogate를 Java의 전체 JSON 트리에서 400으로 거부한다. Python도 실제 UTF-8 인코딩을 검증해 400으로 처리한다. 한글·정상 이모지·원문 저장은 실제 통신으로 보존을 확인했다.
- 검증 도구는 시작·종료 명령과 같은 제어 잠금을 사용하고, Redis 변경 전에 PID·시작 시각·실행 경로·포트의 실제 서버 PID를 확인한다. 다른 Redis를 수정하거나 프로세스 복구 기록을 잃지 않도록 보호했다.
- `./run_python.sh scripts/package_backend.py`는 전체 테스트를 다시 실행한 PASS 기록과 현재 소스·빌드·의존성·테스트 설정의 SHA256을 대조한 뒤 전달 ZIP을 만들고, ZIP CRC와 파일별 해시를 검사한다.
- Redis 설치 스크립트의 새 소스 추출·빌드·설치 분기도 별도 디렉터리에서 실제 실행해 성공했다. 공식 소스의 핀 SHA256을 확인했고, 기존 활성 바이너리와 소스트리는 변경하지 않았다.

## 구현 범위와 남은 일

전성민의 백엔드 범위는 Java API·엄격한 입력 검증·내부 Python HTTP 연결·H2 이력·중복 없는 이전 PR 수 집계·Redis 선택 캐시·오류·실행 스크립트·검증·문서다. 모델/피처를 제공한 정하랑의 기존 원본 `predict.py`, `pr_features.py`, `model_r1.json`, `model_meta.json`은 Git 원본과 바이트가 같다. 강현빈의 R3 실험은 이 백엔드 구현과 별도다.

`repo_prior_prs`는 이 서버가 관측한 PR의 근사치다. 같은 저장소 요청은 이력 일관성을 위해 모델 통신 중에도 DB 행 잠금을 유지하므로, 긴 대기열이 생기면 15초 잠금 시간 초과가 가능하다. Redis 장애는 우회하지만 모델 서버 장애를 캐시가 대신하지는 못한다. DB에는 실제 머지 결과 칸을 마련했으나 실제 결과 수집·정확도 집계는 구현하지 않았다.

GitHub URL 자동 수집과 공용 배포는 이번 로컬 구현에 포함하지 않았다. 팀 최신 main(`3fa08a4`)의 R3 결과를 반영한 뒤, 로컬 `index.md`의 API 절과 역할 분담에 이번 구현·구조도·캡처를 반영했다. 원격 사이트 게시·영상 녹화·LMS 제출은 수행하지 않았다. 짧은 API 데모와 인계 순서는 [HANDOFF](HANDOFF.md)에 있다.

실행은 [README](../README.md), 직접 코드를 따라 읽을 때는 [CODE_REVIEW](CODE_REVIEW.md), 캐시를 만져볼 때는 [REDIS_LAB](REDIS_LAB.md)을 참고한다.
