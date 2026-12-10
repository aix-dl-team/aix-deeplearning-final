# 예측 API의 명세를 커밋 전에 검사하기

[API 명세](../../api/API_SPEC.md)의 ‘변경 전에 확인할 동작’이 판정 기준이다. [저장소 작업 지침](../../../AGENTS.md)에 따라 두 Codex 에이전트가 가능한 반례를 독립적으로 검토하고, 실제 HTTP 테스트가 응답과 DB 기록을 확인한다.

## 실행

기존 [Java 21·Python 가상환경·Gradle 준비](../README.md)를 마친 뒤 저장소 루트에서 로컬 훅을 한 번 활성화한다.

```sh
git config --local core.hooksPath .githooks
```

API 관련 변경을 커밋하면 훅은 Git 인덱스의 파일을 임시 디렉터리에 내보낸다. 해당 소스로 JAR를 빌드하고, 로컬 포트와 일회용 파일 H2에서 계약 시험을 실행한다. 실패하면 Git이 커밋을 중단한다. 커밋 훅 자체는 AI 호출 없이 실행된다. 훅 설치 여부는 각 클론의 로컬 설정에 따른다.

작업 중에도 다음 두 명령으로 같은 HTTP 검사를 실행할 수 있다. 결과는 `code/backend/artifacts/api_contract_verification.json`에 기록된다.

```sh
./code/backend/gradlew -p code/backend bootJar
./run_python.sh scripts/verify_traffic.py --contract-only
```

## 2026-12-10 검토와 실행

- 독립 검토에 사용한 모델은 [GPT-6.2 Astra](../../../.codex/agents/api_contract_reader.toml)와 [GPT-6.2 Sol](../../../.codex/agents/api_contract_challenger.toml)이다. 두 모델 모두 기존 HTTP 장애 시험이 요청 ID와 모델 호출 횟수를 확인해도 저장된 **확률이 바뀐 재응답**을 놓칠 수 있다고 지적했다.
- 이를 바탕으로 재시작 후 첫 응답과 재응답의 JSON 전체, 요청 ID, 캐시 상태, 저장 이력을 대조하는 검사를 작성했다. 응답 본문의 `elapsed_ms`는 최초값을 보존하고, `X-Processing-Time-Ms`는 각 HTTP 요청에서 새로 측정한다. 서로 독립적인 Python·Spring 추론에서는 확률·버전·피처를 비교한다.
- 실제 R1과 Spring을 연결해 입력 10종 모두에서 확률, 모델 버전, 저장 피처 17개가 일치했다. 같은 키로 6건을 동시에 보냈을 때 모델 추론 1회와 성공 이력 1건을 확인했다. 응답 유실 후 Spring을 재시작한 경우도 최초 결과를 반환했고 모델 추가 호출은 0회였다.
- 별도 로컬 Git 복사본에서 H2로부터 재전송 결과를 읽을 때 확률만 `0.0`으로 반환하도록 바꿨다. 잘못된 변경을 스테이징하고 작업 파일은 정상으로 돌려 둔 상태에서도, 커밋 훅이 `replay changed merge_probability: 0.9165 -> 0.0`으로 종료했고 커밋은 생성되지 않았다. 정상 소스를 스테이징한 뒤 같은 훅의 다섯 시나리오가 통과하고 커밋이 생성됐다. 차단을 확인한 항목은 동일 키에 다른 본문으로 요청한 뒤 최초 본문을 다시 보낸 시험이다.

동일한 잘못된 변경을 기준 커밋 `535f9d6`의 격리 복사본에도 적용해 당시의 HTTP 장애 시험을 다시 실행했다. 15개가 모두 통과했고, 별도 HTTP 클라이언트로 같은 키를 두 번 보냈을 때 동일 ID에서 최초 확률 `0.9165`, 재응답 확률 `0.0`을 관측했다. 이 비교의 범위는 기존 HTTP 장애 시험이다. 기존 Java 단위 테스트에는 재생 객체 전체를 비교하는 검사도 있다.
