# 요청 하나를 따라 읽는 코드 리뷰

Spring Boot는 익숙하지만 Python과 Redis는 처음이라는 기준으로 읽는다. 파일 전체를 외우기보다 **한 요청이 들어와 확률을 반환하고 DB에 남을 때까지** 호출되는 메서드를 따라간다.

## 먼저 알고 볼 경계

- Java: 입력 검증, 이력 수 계산, 모델 HTTP 호출, 캐시, 결과 저장과 외부 응답.
- Python: 제공된 공통 함수로 피처 17개 계산, 기존 R1 모델 추론.
- H2: 요청·결과와 고유 PR 이력의 영속 저장소.
- Redis: 버려져도 모델로 다시 계산할 수 있는 예측 확률의 임시 저장소.

```text
POST /predict
  → RequestValidator.validate
  → PredictionService.predict
      → DB transaction / 이전 PR 수 확정
      → InferenceClient.prepare → Python 공통 피처 계산
      → RedisPredictionCache.get
          HIT    : 캐시 확률 사용
          MISS   : InferenceClient.infer → Redis에 확률 저장
          BYPASS : InferenceClient.infer
      → PredictionStore.save → DB commit
  → 기존 3개 필드 + 이번 요청의 추적/캐시/시간 헤더
```

## 1. Controller: 외부 HTTP 약속

파일: [PredictionController.java](../src/main/java/com/aix/prmerge/api/PredictionController.java)

먼저 `predict()`만 읽는다. `@RequestBody JsonNode`로 본문을 받고, 검증된 요청을 Service에 전달한다. 결과를 `merge_probability`, `model_version`, `elapsed_ms` 세 필드로 반환한다. 요청 ID·캐시 상태·Spring 처리 시간은 헤더로 제공한다.

`JsonNode`를 쓴 이유는 제목·줄 수 등 원문의 타입과 null을 보존하면서 엄격히 검사하기 위해서다. 자동 숫자 변환이나 기본값 보충으로 학습 때의 입력 의미를 바꾸지 않는다. 구조 검증 뒤에는 `ValidatedRequest` record로 원문과 이력용 메타데이터를 묶는다.

확인 질문:

1. HTTP 요청을 받는 코드와 예측 순서를 결정하는 코드는 각각 어디인가?
2. `X-Request-ID`를 알면 어떤 기록을 조회할 수 있는가?
3. 캐시 HIT이라고 응답 JSON에 마음대로 필드를 추가하지 않은 이유는 무엇인가?

공통 오류 처리는 [ApiExceptionHandler.java](../src/main/java/com/aix/prmerge/api/ApiExceptionHandler.java)를 본다. 기대한 입력/모델 오류와 예상하지 못한 내부 실패를 같은 오류 envelope로 정리하며 내부 예외 상세를 응답에 노출하지 않는다.

## 2. Validator: 형태 검사와 피처 계산은 다르다

파일: [RequestValidator.java](../src/main/java/com/aix/prmerge/api/RequestValidator.java)

`validate()`의 순서와 `optionalLong()`, `validateCommits()`, `validateFiles()`를 본다.

- 필수값 누락·배열 대신 문자열·음수 줄 수·문자열 숫자는 400이다.
- 지원하지 않는 에이전트나 변경 파일 행이 전혀 없는 PR은 422다.
- 파일명/추가·삭제 줄 수의 누락·null은 기존 Python 함수가 처리하므로 그대로 둔다.
- non-empty `commits`가 있으면 최상위 `files`보다 우선한다. `commits`가 없거나 비었을 때만 `files`로 넘어간다.
- `created_at`은 타임존이 있는 ISO 문자열로 받고, 이력 비교용 `Instant`로 변환한다. 원문 JSON의 값은 따로 보존한다.

여기서는 테스트 파일을 판별하거나 추가 줄 수를 합산하지 않는다. **검증은 Java, 모델 피처 계산은 Python**이라는 경계를 지킨다.

확인 질문:

1. `"additions":"5"`와 `"additions":5`가 같은 입력으로 처리되면 어떤 문제가 생길 수 있는가?
2. `commits`에 빈 파일 목록이 있고 최상위 `files`에 파일이 있으면 어느 쪽을 사용해야 하는가?
3. 파일 줄 수의 null을 Java에서 0으로 바꾸지 않는 이유는 무엇인가?

경계 사례는 [RequestValidatorTests.java](../src/test/java/com/aix/prmerge/api/RequestValidatorTests.java)에서 하나씩 실행해 볼 수 있다.

## 3. Service: 실제 예측의 순서

파일: [PredictionService.java](../src/main/java/com/aix/prmerge/service/PredictionService.java)

`predict()`를 위에서 아래로 읽는다. `store.inTransaction()` 안에서 이전 PR 수를 확정한 뒤 원본의 복사본에만 해당 값을 넣는다. 이후 피처 준비 → 캐시 조회 → 필요한 경우 추론 → 저장 순서로 진행한다.

`cached.status()`의 세 분기를 먼저 본다. HIT에서는 `infer()`를 건너뛰지만, 아래의 `store.save()`는 여전히 실행된다. 따라서 같은 PR을 반복 조회해도 이번 요청의 ID와 기록은 새로 남는다.

모델이 교체돼 준비한 버전과 추론 서버 버전이 다르면 다시 준비하는 재시도를 한 번 수행한다. 계속 달라지면 실패로 반환한다. 오래된 피처·새 모델을 섞은 결과를 성공으로 저장하지 않는다.

확인 질문:

1. 같은 원본 요청인데 `repo_prior_prs`가 달라지면 캐시 키가 같아야 할까?
2. HIT에서 바로 return하지 않고 DB 저장까지 진행하는 이유는 무엇인가?
3. `elapsed_ms`, DB의 `processing_before_save_ms`, 헤더의 `X-Processing-Time-Ms`는 각각 어디까지 재는가?

`elapsed_ms`는 현재 피처 준비 시간과 실제 수행한 추론 시간만 합친다. HIT의 추론 시간은 0이며 이전 요청 시간을 복사하지 않는다. 헤더는 transaction commit 뒤 측정한다. 클라이언트 HTTP 시간은 별도다.

## 4. Model Client: Java가 Python에 요청하는 곳

파일: [InferenceClient.java](../src/main/java/com/aix/prmerge/model/InferenceClient.java)

`prepare()`와 `infer()`가 각각 내부 HTTP 요청을 보낸다. `post()`는 연결·응답 timeout, 오류 상태, JSON 형식을 처리한다.

| 내부 호출 | 보내는 것 | 받는 것 |
| --- | --- | --- |
| `/internal/prepare` | 이전 PR 수가 확정된 PR JSON | 모델 버전, 피처 17개, 피처 해시, 준비 시간 |
| `/internal/infer` | 준비한 모델 버전과 피처 | 확률, 모델 버전, 실제 추론 시간 |

캐시 키는 [PreparedPrediction.java](../src/main/java/com/aix/prmerge/model/PreparedPrediction.java)의 `cacheKey()`에서 만든다. `prmerge:v1:모델버전:피처해시` 형태다. Python이 계산한 최종 피처를 사용하므로 Java에서 파일 순서를 바꾸거나 피처 계산을 중복 구현하지 않는다.

확인 질문:

1. 왜 PR 번호 하나만 캐시 키로 쓰면 안 되는가?
2. 모델 버전을 키에 넣으면 모델 교체 후 기존 캐시는 어떻게 되는가?
3. HIT이어도 Python 서버가 필요한 이유는 무엇이며, 이 설계의 추가 비용은 무엇인가?

Python 쪽에서는 [model_server.py](../../api/model_server.py)의 `prepare()`, `infer()`와 lifespan만 먼저 보면 된다. 실제 피처 계산은 기존 `pr_features.build_features()`를 호출한다. 모델 로딩은 서버 시작 시 한 번이다.

## 5. Cache: 없어도 예측은 동작한다

파일: [RedisPredictionCache.java](../src/main/java/com/aix/prmerge/cache/RedisPredictionCache.java)

`get()`과 `put()`을 읽는다. Java는 Redis에 모델 파일이나 요청 전체를 넣지 않고 확률만 저장한다.

| 상태 | 의미 |
| --- | --- |
| HIT | 올바른 캐시 확률이 있어 추론 생략 |
| MISS | 키가 없거나 값이 손상돼 모델로 계산한 뒤 캐시 채움 |
| BYPASS | 캐시 기능을 껐거나 Redis 장애로 우회 |

만료 시간은 설정된 TTL을 사용한다. Redis 오류를 감지하면 결과 계산을 실패시키지 않고 원래 추론으로 돌아간다. 이후 2초 동안 캐시 접근을 건너뛰어 매 요청이 연결 timeout을 기다리지 않게 한다. 이 짧은 우회가 완전한 운영용 장애 관리 시스템을 뜻하지는 않는다.

확인 질문:

1. TTL 만료와 `allkeys-lru` 메모리 제거는 어떻게 다른가?
2. 캐시가 죽었는데 모델이 살아 있으면 왜 계속 응답할 수 있는가?
3. 모델 서버까지 죽었을 때도 이 캐시가 대신 응답해 줄 수 있는가?

세 번째 질문은 이 구현에서는 **그렇지 않다**. HIT 판단 전에 Python의 현재 피처·버전을 확인해야 하기 때문이다. 이 비용과 효과는 실제로 측정해서 설명한다.

## 6. Store: 이력의 기준과 transaction

파일: [PredictionStore.java](../src/main/java/com/aix/prmerge/persistence/PredictionStore.java)

`inTransaction()`, `resolvePrior()`, `save()`를 순서대로 본다. 쿼리의 대상은 [schema.sql](../src/main/resources/schema.sql)에 있다.

- `prediction_log`: 매 성공 요청의 원문·피처·결과·모델·시간·캐시 상태.
- `observed_prs`: 저장소와 PR 번호로 구분한 고유 관측 PR.
- `repo_locks`: 같은 저장소의 이전 PR 수 계산과 관측 기록을 일관되게 처리하기 위한 잠금 행.

명시적으로 받은 `repo_prior_prs=0`도 사용자가 제공한 값이다. 값이 없을 때만 이력을 조회한다. 같은 PR 재예측은 자신을 제외하며, 생성 시각이 있으면 엄격히 이전인 PR만 센다. 생성 시각을 모르는 기록은 그 비교에서 제외한다.

확인 질문:

1. 예측 요청을 두 번 했다고 과거 PR 수가 두 개 늘어나면 왜 안 되는가?
2. DB 저장이 실패하면 관측 PR 이력도 함께 취소돼야 하는 이유는 무엇인가?
3. 모델 HTTP 호출 중에도 같은 저장소의 DB 잠금을 유지하는 장점과 비용은 무엇인가?

Redis 캐시는 재계산 가능한 값이고 DB 기록이 원본이다. DB 저장에 실패하면 성공 응답을 반환하지 않는다. 캐시를 채운 뒤 DB가 실패해도 그 캐시 값은 해당 모델·피처로 재계산 가능한 값이며, 요청 로그와 분산 transaction을 구성하지는 않는다.

## 짧게 만져볼 순서

1. Swagger에서 제공 예제를 보내고 확률·세 응답 필드·세 헤더를 확인한다.
2. 받은 요청 ID로 `/predictions/{id}`를 열어 원문과 실제 사용 피처를 본다.
3. 같은 입력을 다시 보내 캐시 상태를 확인한다. 기존 캐시 여부에 따라 처음부터 HIT일 수도 있다.
4. 예제 파일의 복사본에서 `agent`를 지워 400, 미지원 이름으로 바꿔 422를 확인한다.
5. TTL을 짧게 해 만료 후 다시 추론하는지 본다.
6. 전용 Redis를 중단하고 BYPASS에서도 요청·결과가 DB에 남는지 확인한다.

직접 바꿔볼 때는 원본 `example_request.json`과 모델·피처 파일을 유지하고 요청 복사본을 사용한다. 실행 옵션은 [README](../README.md)에 있다.
