# 트래픽 급증·종료·응답 유실 대응

현재 구현은 로컬 Java·Python·H2·선택 Redis의 단일 스택을 대상으로 한다. 요청을 무제한 쌓지 않고 처리 상한과 대기 시간을 정하며, 성공 응답을 잃었을 때 같은 요청을 안전하게 확인하는 것이 목적이다.

**최종 검증:** 2026-12-04 09:51:39~09:53:27 KST에 Java 260개·Python 263개, 기존 고립 HTTP 36개·신규 트래픽/종료 15개·자동 감시 복구 6개 모두 PASS했다. [검증 요약](verification-summary.json)의 `traffic_and_shutdown`, `supervisor_recovery`에 이번 실행 근거가 있다. 이전 응답 시간 실측을 이번 기능의 성능 입증으로 사용하지 않는다.

## 1. 현재 기본값과 응답

| 항목 | 기본값·범위 |
| --- | --- |
| Java 애플리케이션 동시 처리 | `/predict`·`/predictions` 합계 8개. 초과 시 429, 애플리케이션 대기열 없음 |
| POST 요청 본문 | 1,048,576바이트(1MiB), 초과 시 413 |
| 요청 처리 예산 | 8,000ms. 모델·DB 행 잠금 대기를 남은 시간으로 줄이고 저장·커밋 전 만료 검사 |
| 모델 HTTP | 연결 500ms, 각 prepare/infer 호출 전체 응답 최대 3,000ms. 남은 예산이 더 짧으면 축소 |
| 모델 회로 | prepare·infer별 연속 장애 3회 후 2,000ms OPEN, 이후 한 호출로 복구 확인 |
| H2 | 파일 DB, `LOCK_TIMEOUT=1000`, `WRITE_DELAY=0`. 행 잠금 시간은 남은 예산으로 축소 후 원래 값 복구 |
| Hikari 연결 풀 | 최대 8개, 연결 획득 대기 500ms, validation 250ms |
| Tomcat | 최대 스레드 32개, 연결 128개, accept 대기 32개, 연결·본문 읽기 비활성 대기 2초·keep-alive 5초 |
| Redis | 연결·명령 각각 100ms, 실패 뒤 2초 BYPASS, 확률 캐시 TTL 60초 |
| Python 모델 | 워커 내 동시 처리 기본 8개, 본문 1MiB, 본문 전체 읽기 기본 2초. 작업 나이 30초 초과 시 STALLED |

Java의 `MAX_IN_FLIGHT`, `MAX_REQUEST_BYTES`, `REQUEST_BUDGET_MS`, `MODEL_TIMEOUT_MS`로 관련 기본값을 조정한다. 나머지 설정은 `application.yaml`과 모델 클라이언트의 `app.model.circuit.*` 속성이다. Python은 `MODEL_MAX_IN_FLIGHT`, `MODEL_MAX_REQUEST_BYTES`, `MODEL_BODY_READ_TIMEOUT_MS`, `MODEL_TASK_STALL_MS`를 사용한다. 상한을 높이기 전에 메모리·스레드·실제 처리량을 따로 측정해야 한다.

애플리케이션 대기열이 없다는 말은 OS·Tomcat·DB의 모든 대기가 없다는 뜻이 아니다. 연결·스레드·accept 큐의 구별은 [Tomcat 공식 HTTP Connector 문서](https://tomcat.apache.org/tomcat-11.0-doc/config/http.html)를 참고한다. 8초 예산도 느린 네트워크 업로드부터 응답 수신까지의 절대 SLA가 아니다. Java는 동기 작업의 예산 만료를 검사하고, 그 뒤 별도 백그라운드 작업이 로그를 커밋하는 방식은 사용하지 않는다.

Java에서 불완전한 본문의 읽기 timeout이 발생하면 컨테이너가 이미 응답을 시작했을 수 있다. 이 경계에서는 연결 종료·컨테이너 오류가 발생할 수 있으며 400 같은 애플리케이션 JSON 응답을 보장하지 않는다. Python 직접 호출은 본문 전체 읽기가 2초를 넘으면 408 `request_body_timeout`과 `Connection: close`를 반환하고 대기 슬롯을 돌려준다. Python의 408은 Java 외부 API의 전체 요청 예산 504와 구별한다.

| HTTP | 처리 |
| --- | --- |
| 400·409·413·422 | 입력·재시도 키·본문 크기를 확인한다. 그대로 자동 재시도하지 않는다 |
| 429 | 동시 처리 포화. `Retry-After: 1`을 참고해 같은 키로 나중에 재시도 |
| 503 | 종료 중, 모델 처리 포화(`model_busy`), 모델 회로 OPEN, DB 잠금·연결의 일시 장애. `Retry-After: 1` |
| 504 | 요청 예산 만료. 같은 키로 다시 확인. `Retry-After`는 보장하지 않음 |
| 500 | 모델·응답·영속 저장 오류. 복구 가능성이 있으면 같은 키로 횟수를 제한해 재시도 |

모델 입력 오류 400/422, 버전 변경 409, 유효한 `model_busy` 503은 회로의 장애 횟수로 세지 않는다. 버전 변경은 기존처럼 한 번만 prepare부터 다시 시도한다. 회로와 Redis BYPASS 상태는 Java 프로세스 내부 상태이므로 재시작 후 초기화된다.

## 2. 응답을 못 받았을 때

첫 시도부터 한 논리 요청에 고유한 `Idempotency-Key`를 지정한다. 허용 문자는 영문·숫자·`._:-`, 길이는 1~128자다. 같은 요청의 모든 재시도에는 **동일 키·동일 JSON**을 사용한다.

```sh
./run_python.sh scripts/predict_resilient.py code/api/example_request.json \
  --idempotency-key prediction-example-001 --attempts 4
```

재시도 도우미는 기본 최대 4회, HTTP 요청 timeout 11초·연결 1초를 사용한다. 네트워크 오류와 429/500/502/503/504에만 재시도하고, 1·2·4초의 상한 있는 backoff에 최대 0.2초 jitter를 더한다. 숫자 `Retry-After`도 최대 4초 범위에서 참고한다. 키를 생략하면 한 실행 안에서 유지할 키를 생성해 stderr에 출력한다. 도우미를 다시 실행할 때도 같은 논리 요청이라면 출력됐던 키를 `--idempotency-key`로 넘긴다.

서버가 이미 커밋했다면 H2의 최초 결과와 `X-Request-ID`를 돌려주며 모델·로그·관측 PR을 추가하지 않는다. 객체 필드 순서는 무시하지만 배열 순서·값·`null`과 누락은 구별한다. 다른 JSON으로 같은 키를 쓰면 409다. 새 논리 요청, 또는 새 모델로 다시 평가할 요청에는 새 키를 만든다.

Idempotency 결과는 Redis TTL과 관계없이 같은 H2 파일에 남는다. 자동 TTL·청소는 구현하지 않았다. 키·예측 로그·관측 이력은 key→repo 잠금 순서의 한 트랜잭션으로 저장한다. 커밋 전 실패는 재시도할 수 있고, 커밋 후 응답 유실은 저장 결과로 확인한다. 응답의 확률·버전·`elapsed_ms`와 캐시 상태는 최초 값, `X-Processing-Time-Ms`는 현재 재조회 처리 시간이다.

이 기능은 추론 CPU 작업이 생애 전체에서 반드시 한 번만 실행된다는 보장이 아니다. 커밋 전 중단 뒤에는 추론을 다시 실행할 수 있다. 성공 결과를 한 번 기록하고 재사용하는 범위다. H2 파일 삭제·교체나 디스크 손실 뒤까지 결과를 복원하지 않는다.

## 3. 생존과 준비 상태

```sh
curl -i http://127.0.0.1:8080/health
curl -i http://127.0.0.1:8080/ready
```

`/health`의 `UP`은 Java HTTP가 응답한다는 뜻이다. `/ready`는 종료 상태·모델 회로·모델 health와 DB 연결을 짧게 점검해 `READY` 200 또는 `NOT_READY` 503을 반환한다. 503에는 `Retry-After: 1`이 있다. 실제 추론, 빈 처리 슬롯, Redis는 점검하지 않으며 동시 상태 점검은 한 개로 제한한다.

Python도 `/health`와 `/ready`를 제공한다. 모델 서버의 과부하·응답 지연은 Java의 요청 예산과 모델 회로로 제한한다. 캐시 HIT도 prepare를 호출하므로 Redis가 모델 전체 장애를 대신하지는 못한다. 이미 커밋된 Idempotency 결과 재전송은 모델 호출이 필요 없다.

## 4. 감시 실행과 종료

기본 환경과 JAR를 준비한 뒤 저장소 루트에서 foreground 감시기를 실행한다. 이 명령은 프로젝트의 기존 기본 스택을 먼저 재시작하므로 작업 중인 요청이 없는 시점에 사용한다.

```sh
./run_python.sh scripts/supervise_stack.py --skip-build
```

처음 빌드까지 하려면 `--skip-build`를 생략한다. 감시기는 자신이 시작해 PID·시작시각·명령이 일치하는 프로세스만 관리한다. 기본 2초 간격으로 Java `/health`의 `UP`과 Python `/health`의 `ok`를 확인하고 연속 5회 상태 실패 또는 자식 프로세스 종료 시 스택을 재시작한다. backoff는 1·2·4초이며 60초 안에 3회 재시작 한도를 넘으면 감시를 중단한다. 다른 start/stop이 상태 세대를 바꾸면 그 명령을 존중하고 감시를 끝낸다.

처리 슬롯이 찬 `/ready` 상태만으로 모델 프로세스를 재시작하지 않는다. Python은 실행 중 작업이 `MODEL_TASK_STALL_MS` 기본 30초를 넘으면 `/health`를 503 `STALLED`로 표시하고 감시기는 이 상태의 연속 실패를 재시작 근거로 사용한다. 이 기준은 native 교착을 판별하는 증명이 아니므로 정상 장시간 작업도 설정값을 넘으면 복구 대상이 될 수 있다. 모델 호출 deadline·회로·처리 슬롯 상한으로 영향을 제한하지만, 이미 실행 중인 native 스레드를 개별적으로 즉시 강제 취소하지는 않는다.

감시기 자체가 종료되면 추가 자동 복구는 없다. 한 컴퓨터의 foreground 감시이며 OS 서비스 등록, 다중 호스트 failover, 무중단 rolling 배포를 제공하지 않는다.

정상 종료는 감시기 터미널의 Ctrl+C 또는 기록된 스택의 `./stop_stack.sh`를 사용한다. Java는 graceful shutdown과 단계별 10초 유예를 설정했고 Python 실행 인자에도 graceful 10초가 있다. 새 연결을 막고 기존 요청 완료를 기다리는 동작은 [Spring Boot 4.0 공식 graceful shutdown 문서](https://docs.spring.io/spring-boot/4.0/reference/web/graceful-shutdown.html)의 설명을 따른다. 서버가 이미 새 연결을 받지 않는 단계라면 클라이언트는 오류 JSON 대신 연결 실패를 볼 수도 있다.

장애 복구 재시작에서는 감시기가 소유한 자식에만 SIGCONT·SIGTERM을 보내고 총 20초 drain 뒤 남은 소유 프로세스에 한해 강제 종료한다. 사용자의 Ctrl+C/SIGTERM 종료 요청에는 이 강제 복구 경로를 사용하지 않는다.

SIGKILL은 처리기가 가로채거나 무시할 수 없으므로 응답 완료를 보장할 수 없다. [Python 공식 signal 문서](https://docs.python.org/3/library/signal.html#signal.SIGKILL)에서도 이 제한을 명시한다. 클라이언트는 성공·실패를 추측하지 말고, 서버 복구 후 같은 키·JSON으로 결과를 다시 확인한다. Java의 HTTP 취소 또한 이미 시작한 Python native 계산의 즉시 중단을 보장하지 않는다.

## 5. 보장 범위와 검증 보고

이 확장은 단일 Java 인스턴스·같은 H2 파일을 유지하는 로컬 스택의 과부하 거부·유한 대기·복구·재전송을 다룬다. 트래픽 총량 무제한 처리, 모든 장애에서 HTTP 응답 수신, 호스트·디스크 장애 시 HA, 캐시 키별 분산 잠금·stampede 방어는 구현하지 않았다.

전체 재실행은 저장소 루트에서 `./verify_project.sh`다. 이번 검증은 별도 H2 경로를 `DB_URL`로 지정했고, 종료 후 원래 DB·기본 스택을 복원했다. 기존 최근 이력 100건 동일·복원 후 예제 확률 `0.9165`·Java `/ready` 200을 확인했다. 이 복원 확인은 09:53:30 KST에 끝났으며 정상 예제 1건만 원래 DB에 추가됐다.

| 실제 검증 | 관측 결과 |
| --- | --- |
| 동시 한도 2로 고정하고 요청 22개 | 처리 중 2개 성공, 나머지 20개 429·Retry-After. 추가 모델 작업 없음 |
| Content-Length·chunked 본문 초과 | 둘 다 413, 이후 정상 요청 200 |
| 불완전한 본문 | 이 Tomcat에서 500·연결 종료, 전체 4,026.367ms 후 정리·기록 없음·다음 요청 200 |
| 클라이언트 timeout 뒤 재시도·같은 키 6개 동시 재시도 | 각 논리 요청의 성공 이력·ID는 하나. 동시 6개에서는 prepare/infer 각각 한 번 |
| prepare+infer가 각각 지연 | 전체 900ms 시험 예산으로 HTTP 504, 관측 935.311ms·로그 rollback·이후 회복 |
| prepare/infer별 회로 | 500 세 번 뒤 네 번째 503, 상류 호출 3개. 복구 대기 후 200 |
| 정상 모델 포화 | 각각 네 번의 503 `model_busy`, 회로는 열리지 않고 이후 200 |
| SIGTERM | 진행 중 요청 200·새 연결 거부·graceful 완료·재시작 후 같은 ID |
| 커밋 전 SIGKILL | 연결 단절·미완료 이력 rollback·같은 키 재시도 한 결과 |
| 커밋 후 응답 유실+SIGKILL | 재시작 후 모델을 실패시켜도 원래 ID·응답 재전송, 추가 모델 호출 0 |
| 자동 감시의 실제 Java/model SIGKILL, model SIGSTOP | 각 자동 복구·DB 보존·실모델 추론 회복 |
| 외부 명시 stop·감시기 SIGTERM | 부활 없음·자신의 고립 자식만 정리 |

원자료는 `code/backend/artifacts/project_verification.json`, `traffic_verification.json`, `supervisor_verification.json`이고 ZIP에도 포함한다. Python 263개에는 모델 142개·도구 31개·재시도 7개·감시기 27개·이전 초안 56개가 포함된다. native SLA는 가짜 단조 시계로 30초 경계·HTTP 취소 후 유지·실제 완료 후 회복을 검사했고, 자동 감시의 무응답 복구는 실제 SIGSTOP으로 따로 확인했다. 30초 넘는 실제 R1 계산을 만들거나 운영 처리량을 측정한 것은 아니다.
