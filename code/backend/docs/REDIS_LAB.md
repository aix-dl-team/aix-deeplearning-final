# Redis 직접 확인하기

이 실습은 같은 예측을 다시 요청했을 때 Redis가 무엇을 저장하고 언제 모델 추론으로 돌아가는지 확인한다. 먼저 [실행 안내](../README.md)의 환경 준비를 마치고, 모든 명령은 저장소 루트 `final_project`의 같은 터미널에서 실행한다. 기본 포트는 Java `8080`, Python `8001`, 프로젝트 전용 Redis `6380`이다.

실습 중 요청은 H2에 남는다. `run_stack.sh`로 재시작하면 Redis의 임시 캐시는 사라지고 H2의 요청 기록은 유지된다. 여기서 제시하는 `MISS → HIT → MISS`는 확인할 동작이며, 실행 시간 측정 결과가 아니다.

## 1. 캐시를 2초만 유지하기

```sh
./run_stack.sh --ttl 2
mkdir -p .runtime/redis-lab
```

이 명령은 기존에 스크립트가 띄운 스택을 종료하고 다시 실행한다. 이번에는 `--external-redis`를 사용하지 않는다. 전용 Redis가 새로 시작하므로 기존 캐시가 없다. 처음 실행할 때는 Java 빌드를 생략하지 않는다.

아래 블록 전체를 한 번에 실행한다. 두 번째 요청은 첫 요청 직후에 보내고, 세 번째 요청은 만료 시간을 넘긴 뒤 보낸다.

```sh
curl --fail-with-body -sS -D .runtime/redis-lab/first.headers \
  -o .runtime/redis-lab/first.json \
  -H 'Content-Type: application/json' \
  --data-binary @code/api/example_request.json \
  http://127.0.0.1:8080/predict
curl --fail-with-body -sS -D .runtime/redis-lab/second.headers \
  -o .runtime/redis-lab/second.json \
  -H 'Content-Type: application/json' \
  --data-binary @code/api/example_request.json \
  http://127.0.0.1:8080/predict
sleep 3
curl --fail-with-body -sS -D .runtime/redis-lab/expired.headers \
  -o .runtime/redis-lab/expired.json \
  -H 'Content-Type: application/json' \
  --data-binary @code/api/example_request.json \
  http://127.0.0.1:8080/predict
awk 'tolower($0) ~ /^x-cache:/ {print FILENAME, $0}' .runtime/redis-lab/*.headers
```

| 파일 | 확인할 `X-Cache` | 처리 |
| --- | --- | --- |
| `first.headers` | `MISS` | 피처 준비 → Redis에 값 없음 → 모델 추론 → 확률 저장 |
| `second.headers` | `HIT` | 피처 준비 → 저장된 확률 사용 |
| `expired.headers` | `MISS` | 만료된 값 대신 모델을 다시 추론 |

다른 요청을 동시에 보내지 않는 조건이다. 첫 요청과 두 번째 요청 사이에 2초 이상 걸리면 두 번째도 MISS일 수 있다. `BYPASS`이면 캐시 비활성화나 Redis 연결 문제부터 확인한다. `second.json`의 `elapsed_ms`에는 이번 피처 준비 시간만 들어가며, 첫 응답의 시간을 재사용하지 않는다.

## 2. 실제 키·값·TTL 읽기

2초는 명령을 읽으며 확인하기에 짧으므로 60초로 다시 실행한다. 이후 명령을 입력하는 동안 만료되면 예제 요청부터 다시 실행한다.

```sh
./run_stack.sh --skip-build --ttl 60
curl --fail-with-body -sS -D .runtime/redis-lab/inspect.headers \
  -o .runtime/redis-lab/inspect.json \
  -H 'Content-Type: application/json' \
  --data-binary @code/api/example_request.json \
  http://127.0.0.1:8080/predict
request_id=$(awk 'tolower($1) == "x-request-id:" {gsub("\r", "", $2); print $2}' .runtime/redis-lab/inspect.headers)
curl --fail-with-body -sS \
  "http://127.0.0.1:8080/predictions/$request_id" \
  -o .runtime/redis-lab/record.json
cache_key=$(./run_python.sh -c 'import json; print(json.load(open(".runtime/redis-lab/record.json"))["cache_key"])')
.runtime/redis/bin/redis-cli -h 127.0.0.1 -p 6380 GET "$cache_key"
.runtime/redis/bin/redis-cli -h 127.0.0.1 -p 6380 TTL "$cache_key"
```

`GET`은 확률 하나를 반환한다. Redis에는 요청 원문, 전체 응답이나 이전 처리 시간을 넣지 않는다. 응답 JSON은 소수 넷째 자리로 반올림하므로 Redis의 숫자와 자릿수가 다를 수 있다.

`TTL`은 남은 초를 반환한다. `-2`는 키가 없음, `-1`은 키는 있지만 만료 설정이 없음이다. 현재 코드는 저장할 때 TTL을 함께 지정한다. HIT 조회가 TTL을 연장하지는 않는다. 로컬 Redis는 메모리 상한 64MB와 `allkeys-lru` 정책을 사용하므로 메모리 압박이 있으면 TTL 전에 제거될 수도 있다.

프로젝트 접두어의 키만 훑으려면:

```sh
.runtime/redis/bin/redis-cli -h 127.0.0.1 -p 6380 --scan --pattern 'prmerge:*'
```

이 명령은 커서 기반 SCAN을 반복한다. 실습을 위해 다른 키를 읽거나 Redis 전체 데이터를 지울 필요는 없다.

전용 서버의 통계는 다음처럼 읽는다.

```sh
.runtime/redis/bin/redis-cli -h 127.0.0.1 -p 6380 INFO stats
.runtime/redis/bin/redis-cli -h 127.0.0.1 -p 6380 INFO keyspace
```

`INFO`는 키별 필터를 지원하지 않는 **서버 전체 통계**다. 이 실습에서 띄운 전용 `6380`에서만 확인한다. `keyspace_hits`, `keyspace_misses`에는 직접 실행한 GET도 영향을 주므로 API 요청의 HIT/MISS 횟수와 같다고 해석하면 안 된다. 개별 API 요청의 상태는 `X-Cache`와 저장 기록의 `cache_status`로 확인한다.

## 3. 왜 원본 JSON 대신 피처를 키로 쓰는가

키 구조는 다음과 같다.

```text
prmerge:v1:<model_version>:<SHA-256 of final features>
```

Spring이 `repo_prior_prs`를 확정한 뒤 Python의 `/internal/prepare`를 호출한다. Python은 공식 `pr_features.build_features()`로 계산한 최종 17개 피처를 정렬된 JSON으로 직렬화하고 해시를 만든다. Java는 Python이 준 모델 버전과 해시를 사용한다.

| 조건 | 캐시 관점 |
| --- | --- |
| JSON의 필드 순서만 다르고 최종 피처가 같음 | 같은 키를 사용할 수 있음 |
| 학습에 쓰지 않는 추가 필드만 바뀜 | 최종 피처가 같다면 같은 키 |
| 모델 버전이 바뀜 | 이전 버전과 다른 키 |
| `repo_prior_prs`가 달라짐 | 해당 피처가 달라져 다른 키 |
| 피처에 결측값 `null`과 실제 숫자 `0`이 들어감 | 서로 다른 값으로 해시됨 |

모델을 바꿀 때는 새 `model_version`을 함께 제공해야 한다. 버전 문자열을 유지한 채 모델 파일만 교체하는 경우까지 이 키가 감지해 주지는 않는다. 실습을 위해 원본 모델 파일이나 버전을 임의 수정하지 않는다.

먼저 원본을 보존한 채 `repo_prior_prs`만 바꾼 요청을 만든다.

```sh
./run_python.sh - <<'PY'
import json
from pathlib import Path

request = json.loads(Path("code/api/example_request.json").read_text())
request["repo_prior_prs"] = 6
Path(".runtime/redis-lab/prior-6.json").write_text(
    json.dumps(request, ensure_ascii=False, indent=2)
)
PY
curl --fail-with-body -sS -D .runtime/redis-lab/prior-6.headers \
  -o .runtime/redis-lab/prior-6-response.json \
  -H 'Content-Type: application/json' \
  --data-binary @.runtime/redis-lab/prior-6.json \
  http://127.0.0.1:8080/predict
```

응답의 `X-Request-ID`로 `/predictions/{ID}`를 열어 앞선 기록과 `features.repo_prior_prs`, `cache_key`를 비교한다. 확률 자체는 같을 수도 있다. 입력이 다르다고 트리가 반드시 다른 확률을 내는 것은 아니다.

파일별 `additions`/`deletions`의 생략·`null`은 학습 시 결측 처리 규칙을 따른다. 이를 무조건 0으로 바꾸면 최종 피처가 바뀔 수 있다. 반대로 원본에 null이 있다고 모든 경우 해시가 달라지는 것도 아니다. **최종 피처 값**을 비교해야 한다.

`repo_prior_prs`를 생략하면 서버 관측 이력을 사용한다. 따라서 같은 원본 JSON도 다른 PR이 먼저 관측돼 과거 PR 수가 바뀌면 키가 달라질 수 있다. 예제는 명시값 5를 사용하므로 반복 실습의 기준이 고정된다. 같은 PR의 재예측이 관측 PR 수를 계속 늘리지 않도록 `repo.full_name`과 `pr_number`로 구별한다.

## 4. Redis만 내려 BYPASS 확인하기

Python과 Java를 유지한 채 Redis만 내려야 캐시 장애 처리를 볼 수 있다. `stop_stack.sh`는 세 서버를 함께 종료하므로 이 단계에서 사용하지 않는다.

먼저 상태를 확인한다.

```sh
./run_python.sh scripts/local_stack.py status
```

아래 블록은 **Redis 종료 명령을 포함한다.** 프로젝트가 기록한 Redis의 실행 파일 경로·PID·시작 시각과 `6380`의 실제 Redis PID가 모두 일치할 때만 `SHUTDOWN NOSAVE`를 실행한다. `--external-redis`로 띄웠거나 검사에 실패하면 종료하지 않는다. 공유 Redis의 포트로 바꾸어 실행하지 않는다.

```sh
./run_python.sh - <<'PY'
import subprocess
from scripts.local_stack import ROOT, load_state, owned_alive

redis_binary = str(ROOT / ".runtime/redis/bin/redis-server")
redis_cli = str(ROOT / ".runtime/redis/bin/redis-cli")
servers = [item for item in load_state() if item["name"] == "redis"]
if len(servers) != 1:
    raise SystemExit("프로젝트 전용 Redis 기록이 없어 종료하지 않습니다.")
server = servers[0]
if not owned_alive(server) or server["command"][0] != redis_binary:
    raise SystemExit("프로젝트 Redis의 PID·시작 시각·실행 경로가 일치하지 않습니다.")
command = [redis_cli, "-h", "127.0.0.1", "-p", "6380"]
info = subprocess.check_output(command + ["INFO", "server"], text=True)
fields = dict(line.split(":", 1) for line in info.splitlines()
              if line and not line.startswith("#") and ":" in line)
if fields.get("process_id") != str(server["pid"]) or not owned_alive(server):
    raise SystemExit("6380의 Redis가 프로젝트 프로세스와 달라 종료하지 않습니다.")
print(f"확인된 프로젝트 Redis PID {server['pid']}만 종료합니다.", flush=True)
subprocess.run(command + ["SHUTDOWN", "NOSAVE"], check=True)
PY
```

그 뒤 같은 요청을 보낸다.

```sh
curl --fail-with-body -sS -i \
  -H 'Content-Type: application/json' \
  --data-binary @code/api/example_request.json \
  http://127.0.0.1:8080/predict
```

Python과 DB가 정상이라면 HTTP 200과 `X-Cache: BYPASS`를 확인할 수 있다. 캐시 조회 실패를 감지한 요청은 모델을 직접 추론한다. Redis 연결·명령 timeout 설정은 각각 100ms이고, 실패 후 2초 동안 캐시 호출을 바로 우회한다. 2초 뒤에는 다음 요청에서 다시 접근을 시도한다. 이 설정이 전체 HTTP 응답 시간을 100ms 이내로 보장하는 것은 아니다.

`BYPASS`는 캐시를 껐을 때도 나오는 상태다. 헤더 하나만으로 장애라고 단정하지 말고 실행 옵션과 `.runtime/stack/java.log`의 Redis 경고를 함께 본다.

복구는 스택 실행 스크립트로 한다.

```sh
./run_stack.sh --skip-build --ttl 60
```

이 명령은 프로젝트의 Java·Python도 재시작한다. Redis는 빈 캐시로 돌아오므로 같은 예제를 연이어 요청해 MISS/HIT을 다시 확인한다. H2에는 장애 중 BYPASS 요청과 복구 후 요청도 남는다. Java 소스를 바꿨다면 `--skip-build`를 빼고 실행한다.

## 5. 면접에서 설명할 수 있는 범위

| 실제 구현·실습으로 설명할 내용 | 추가 근거가 필요한 주장 |
| --- | --- |
| 캐시를 먼저 조회하고 없을 때 추론한 확률을 넣는 cache-aside 구조 | 캐시가 항상 빠르거나 일정 배수만큼 빠르다는 주장 |
| 모델 버전과 최종 피처 해시로 결과를 구별하고 TTL로 만료 | 모델 버전을 잘못 유지한 교체까지 자동 감지한다는 주장 |
| HIT에서도 현재 요청을 DB에 저장하고 이번 처리 시간을 측정 | Redis가 DB나 모델 서버 전체를 대신한다는 주장 |
| Redis 실패 시 모델로 돌아가며 2초 동안 캐시 접근을 우회 | 완성된 circuit breaker나 운영 수준의 장애 대응을 갖췄다는 주장 |
| 로컬 전용 Redis에서 TTL 만료와 장애·복구 동작을 직접 확인 | Redis Cluster·복제·자동 failover·대규모 트래픽 운영 경험 |

**HIT에서도 Python의 `/internal/prepare` HTTP 호출과 피처 계산은 실행된다.** 생략하는 것은 `/internal/infer`의 모델 추론이다. Python 서버가 통째로 꺼지면 Redis에 값이 있어도 준비 단계를 못 거쳐 요청이 실패한다.

작은 R1 모델에서는 추론 비용보다 추가 Redis 왕복 비용이 더 클 수도 있다. 속도를 말하려면 같은 조건에서 캐시 비활성화/MISS/HIT의 HTTP 전체 시간과 요청 수·동시성·적중률을 실제로 측정해야 한다. 응답의 `elapsed_ms`, 헤더 `X-Processing-Time-Ms`, 클라이언트 전체 시간은 측정 범위가 다르다. H2의 `processing_before_save_ms`도 commit 이후 시간인 헤더와 구별한다.

현재 DB의 저장소별 행 잠금은 과거 PR 수 계산을 일관되게 하려는 처리다. 여러 서버가 동시에 같은 키를 추론하는 일반적인 cache stampede를 막는 분산 락을 구현했다고 설명하면 안 된다. 코드는 [요청 하나를 따라 읽는 코드 리뷰](CODE_REVIEW.md)의 Cache 절과 함께 본다.
