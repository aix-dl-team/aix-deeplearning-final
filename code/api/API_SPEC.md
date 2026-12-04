# PR 머지 예측 API: 입력·출력 형식

백엔드 담당(전성민)과 모델 담당(정하랑)이 맞춰 쓰는 약속이다. 바꾸고 싶은 부분이 있으면 이 문서를 고친 뒤 서로 확인한다.

## 서버 구성 및 역할 분담

```text
클라이언트
    ⇅ PR 정보 JSON / 예측 결과
Java + Spring Boot 서버 (외부 API)
    · 입력 검증, repo_prior_prs 처리, H2 저장, Redis 캐시, 오류 처리
    ⇅ 내부 HTTP: /internal/prepare → 캐시 조회 → 필요 시 /internal/infer
Python + FastAPI 서버 (내부 모델 API)
    · 제공된 피처 계산 함수와 R1 모델로 예측
```

로컬 개발에서는 Spring Boot(8080), FastAPI(8001), Redis(6380)를 별도 프로세스로 실행한다. 클라이언트는 Spring Boot의 `POST /predict`를 호출한다. 기존 PR 입력과 외부 응답 3개 필드는 유지한다. 피처 계산은 Java로 옮기지 않고 Python의 `pr_features.build_features()`를 그대로 사용한다. 전체 실행은 저장소 루트에서 `./run_stack.sh`, 종료는 `./stop_stack.sh`다.

| 부분 | 담당 | 범위 |
| --- | --- | --- |
| Java/Spring Boot 백엔드 | 전성민 | 외부 API, 요청 검증, 모델 서버 HTTP 호출, 결과 DB 저장, `repo_prior_prs` 처리, 오류 처리 |
| FastAPI 모델 서버 실행·연결 | 전성민 | `model_server.py`에 내부 HTTP 계약과 검증·오류 처리를 구성. 모델은 프로세스 시작 시 한 번 로드 |
| 피처 계산 함수·R1 모델 | 정하랑 | 피처 계산 규칙과 모델·메타데이터 제공 및 버전 관리. 계산 정합성이나 모델 자체의 문제가 발견되면 함께 확인 |
| 공동 API 명세 | 전성민·정하랑 | 입력·출력·오류·모델 버전 등 공동 계약의 변경을 문서에 반영하고 서로 확인 |

DB는 로컬 파일 H2를 사용한다. Redis에는 확률만 TTL 60초로 저장하며, 연결 실패 시 캐시를 우회해 예측한다. Redis 사용은 선택 가능하고 `./run_stack.sh --no-cache`로 끌 수 있다. 이번 캐시는 학습·동작 확인을 위한 확장이며 성능 개선이 입증되었다는 뜻은 아니다.

Java 프로젝트는 [`code/backend`](../backend/README.md)에 있고, 전체 연결 구조는 [아키텍처 그림](../backend/docs/architecture.png)을 참고한다.

## 한눈에 보기

- 모델: **R1** (겉정보 + 바뀐 코드 통계, 피처 17개, XGBoost). 실험에서 비용 대비 성능이 가장 좋았다.
- 모델 담당의 기존 실험 성능: 과거 PR로 학습하고 미래 PR로 평가했을 때 AUC 약 0.727 (5번 평균). 백엔드 테스트가 재평가한 수치는 아니다.
- 실제로 쓸 모델은 정답이 있는 닫힌 PR 331,008개 전부(2024-12-24 ~ 2026-03-31)로 다시 학습했다. 모델 버전 `r1-xgb-20260331`
- 기존 모델 실험의 처리 시간: 약 3~7ms (피처 계산 포함, 4코어 가상 환경). 현재 Mac의 Java HTTP 시간과 구분한다. Java 연동 실측은 [백엔드 보고 자료](../backend/docs/BACKEND_REPORT.md)를 참고한다.

## 폴더 구성

| 파일 | 내용 |
| --- | --- |
| `pr_features.py` | 입력 JSON → 피처 17개. 학습 코드(DuckDB SQL)와 같은 규칙. **피처는 반드시 이 함수로만 계산한다** |
| `predict.py` | `MergePredictor` 클래스. 모델을 불러오고 `predict(pr_json)`으로 결과를 돌려준다 |
| `model_r1.json`, `model_meta.json` | 모델 파일과 설명(피처 순서, 범주 목록, 학습 기간). 둘은 항상 같이 다닌다 |
| `example_request.json` | 요청 예시 |
| `server_example.py` | 참고용 최소 FastAPI 서버 (`/health`, `/predict`) |
| `model_server.py` | Java가 연결하는 실제 내부 서버. `/health`, `/predict`, `/internal/prepare`, `/internal/infer` |
| `test_pr_features.py` | 학습 피처 파일과 값이 같은지 확인하는 테스트 (원본 데이터 필요) |
| `train_api_model.py` | 모델 파일을 다시 만드는 코드 |

빠른 확인은 저장소 루트에서 프로젝트 가상환경과 requirements를 사용한다. `XGBClassifier` 실행에 필요한 `scikit-learn`도 함께 설치된다.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r code/api/requirements.txt
./run_python.sh code/api/predict.py code/api/example_request.json
```

Python 3.11 이상이 필요하며, macOS OpenMP 등 운영체제별 준비와 전체 서버 실행은 [백엔드 실행 안내](../backend/README.md)를 참고한다.

## 요청 (POST /predict)

```json
{
  "agent": "Claude_Code",
  "title": "fix: handle empty config file",
  "body": "빈 설정 파일을 읽을 때 생기는 오류를 고쳤습니다. 테스트를 추가했습니다.",
  "repo": {"full_name": "example-org/example-repo", "stars": 350, "forks": 40, "language": "Python"},
  "repo_prior_prs": 5,
  "commits": [
    {"sha": "a1b2c3d", "files": [
      {"filename": "src/config.py", "additions": 12, "deletions": 3},
      {"filename": "tests/test_config.py", "additions": 25, "deletions": 0}
    ]}
  ]
}
```

| 필드 | 필수 | 설명 |
| --- | --- | --- |
| `agent` | 예 | `Claude_Code`, `Copilot`, `OpenAI_Codex`, `Cursor`, `Devin`, `Google_Jules` 중 하나 (학습한 6종만 가능) |
| `title`, `body` | 아니오 | PR 제목과 본문. 없으면 빈 글자로 본다. 제목 첫 단어로 작업 종류(fix, feat 등)를 정한다 |
| `repo.stars`, `repo.forks` | 아니오 | 저장소 별·포크 수. 없으면 0 |
| `repo.language` | 아니오 | 저장소 주 언어. 없으면 `unknown` |
| `repo.full_name` | 아니오 | 모델은 안 쓴다. 저장·로그용. 앞뒤 공백 제거와 소문자 변환 후 1024자 이하이며 초과 시 400 |
| `repo_prior_prs` | 아니오 | 같은 저장소에서 먼저 올라온 AI PR 수. 명시값(0 포함)을 우선한다. 없으면 아래 규칙으로 관측 이력에서 계산하며 모르면 0 |
| `pr_number` | 아니오 | 양의 정수. `repo.full_name`과 함께 같은 PR의 반복 요청을 구별한다 |
| `created_at` | 아니오 | 시간대가 있는 ISO 8601 PR 생성 시각. 예: `2026-01-02T10:00:00+09:00` |
| `commits` | `commits`나 `files` 중 하나는 필수 | 커밋마다 바뀐 파일 목록. 파일마다 `filename`, `additions`(추가 줄 수), `deletions`(삭제 줄 수) |
| `files` | 위와 같음 | 커밋 구분 없이 파일 목록만 줄 때. 커밋 1개짜리 PR로 보고 계산한다 |

## 응답

성공 (200):

```json
{"merge_probability": 0.9165, "model_version": "r1-xgb-20260331", "elapsed_ms": 4.2}
```

- `merge_probability`: 머지될 확률 (0~1, 소수 넷째 자리). 낮을수록 먼저 검토할 후보다
- `model_version`: 어떤 모델이 계산했는지. 결과를 저장할 때 꼭 같이 남긴다
- `elapsed_ms`: 이번 요청의 피처 계산 + 실제 모델 추론 시간(밀리초). 캐시 HIT이면 추론은 생략되므로 피처 시간만 포함한다. 과거 요청의 시간을 재사용하지 않는다. HTTP, Redis, DB 대기·저장은 제외한다.

추가 헤더는 `X-Request-ID`(저장 이력 ID), `X-Cache`(`HIT`/`MISS`/`BYPASS`), `X-Processing-Time-Ms`(Java 서비스 진입부터 DB 커밋 완료까지)다. 클라이언트에서 측정한 HTTP 왕복 시간은 이들보다 범위가 넓다.

오류 (공통 형식 `{"error": {"code": "...", "message": "..."}}`):

| 상태 코드 | `code` | 언제 |
| --- | --- | --- |
| 400 | `bad_request` | JSON이 아니거나 `agent`, `commits`/`files`가 없음 |
| 422 | `invalid_pr` | 학습하지 않은 에이전트, 파일 변경 정보가 하나도 없는 PR (학습에서도 뺐다) |
| 500 | `model_error` | 모델 서버 연결·응답 시간 초과, 모델 응답·추론 오류 또는 DB 등 백엔드 처리 실패 |

## 이력 집계와 결과 저장

`repo_prior_prs`는 다음 순서로 정한다.

1. 요청에 숫자가 있으면 그 값을 쓴다. `null`은 미지정과 같다.
2. `repo.full_name` 또는 `pr_number`가 없으면 모르는 값으로 보고 0을 쓴다.
3. 둘 다 있으면 같은 저장소의 **서로 다른 PR**을 센다. 현재 PR은 제외하며 반복 호출은 새 PR로 세지 않는다. 저장소 이름은 공백 제거·소문자로 정규화한다.
4. 현재 PR에 `created_at`이 있으면 생성 시각이 **엄격히 이전인** 이력만 센다. 시각이 없는 과거 이력과 같은 시각·미래 PR은 제외한다. 없으면 지금까지 관측한 다른 PR 수를 쓴다.

성공한 요청만 기록한다. 집계→모델 호출→저장을 한 트랜잭션으로 묶고 저장소 단위 행 잠금으로 동시에 들어온 요청의 집계를 순서대로 처리한다. H2 기본 잠금 대기는 15초, 모델 HTTP 호출별 제한은 3초이며 한 번의 버전 변경 재시도만 허용한다. 같은 저장소에 긴 대기열이 생기면 잠금 시간 초과가 날 수 있다. 이 수는 GitHub 전체 이력이 아닌 **이 서버가 관측한 PR의 근사치**다.

요청 하나마다 아래를 저장해 두면, 나중에 PR이 실제로 머지됐는지 붙여서 **실제 서비스에서의 정확도**를 잴 수 있다.

| 칸 | 예 |
| --- | --- |
| 요청 시각, 저장소, PR 번호(있으면) | 2026-12-01T10:00:00+09:00, example-org/example-repo, 123 |
| 요청 원본 JSON | (그대로) |
| 계산된 피처 17개 | `pr_features.build_features()` 결과 |
| 머지 확률, 모델 버전, 처리 시간 | 0.9165, r1-xgb-20260331, 4.2 |
| 실제 결과 (나중에 채움) | merged / closed / open |

H2 파일은 `code/backend/data/prmerge.mv.db`에 생성된다. `actual_result` 칸은 마련했지만 정답 수집·갱신 API와 서비스 정확도 집계는 아직 제공하지 않는다. 저장 여부 확인은 `GET /predictions/{requestId}` 또는 `GET /predictions?limit=20`(1~100)으로 한다. 이력 API의 `request`/`features`는 JSON 객체이며 `processing_before_save_ms`는 저장 직전까지의 시간이다. 파일 DB와 Redis는 Git에 포함하지 않는다.

## Java ↔ Python 내부 계약

내부 API는 로컬 모델 서버(8001)에만 호출하며 외부 `/predict` 계약과 분리한다. 원본 `predict.py`, `pr_features.py`, 모델·메타데이터는 그대로 사용한다.

| 경로 | 입력 | 출력 |
| --- | --- | --- |
| `GET /health` | 없음 | `status`, `model_version` |
| `POST /internal/prepare` | 기존 PR JSON. Java에서 결정한 `repo_prior_prs` 포함 | `model_version`, `feature_hash`, `features`(17개), `feature_elapsed_ms` |
| `POST /internal/infer` | `model_version`, `features` | `merge_probability`, `model_version`, `inference_elapsed_ms` |
| `POST /predict` | 기존 PR JSON | 기존 3개 필드. Python 단독 점검용 |

`feature_hash`는 피처 JSON을 키 정렬·공백 없이·UTF-8(`ensure_ascii=False`)로 직렬화한 SHA-256이다. `null`을 유지하고 NaN/Infinity는 허용하지 않는다. 캐시 키는 `prmerge:v1:{model_version}:{feature_hash}`다. 요청마다 prepare를 먼저 호출하므로 이력 변화와 모델 버전이 반영된다. 캐시 MISS/BYPASS일 때만 infer를 호출한다. 버전이 바뀌면 내부 infer는 409 `model_version_mismatch`를 반환하며 Java는 prepare부터 한 번 다시 시도한다. 계속 불일치하면 외부에는 500 `model_error`를 반환한다.

Redis에는 확률 숫자만 `SET ... EX 60`으로 저장한다. 실패 시 2초간 조회를 우회하고 모델로 처리하며, Redis 자체에는 64MB 메모리 한도와 `allkeys-lru` 정책을 사용한다. 키 버전에 의해 모델별 결과가 분리되고 TTL로 오래된 값이 사라진다. HIT도 피처 계산·모델 버전 확인을 위한 Python 호출은 필요하므로 **모델 서버 장애를 Redis로 대신 처리할 수 없다.** MISS는 내부 HTTP 두 번이 필요하다. R1 추론이 원래 짧으므로 캐시가 더 빠르다고 가정하지 않는다.

## 꼭 지킬 것

1. **피처는 `pr_features.build_features()`로만 계산한다.** 학습할 때와 계산이 조금만 달라도 모델이 엉뚱한 확률을 낸다. 이 함수는 학습 피처 파일과 무작위 PR 2,989개에서 17개 값이 모두 같은 것을 확인했다.
2. **커밋별 파일 목록(`commits`)을 주는 게 정확하다.** 학습 데이터는 "커밋마다 바뀐 파일"을 모두 더한 값이다. GitHub의 PR 파일 목록(최종 변경만 보여 줌)을 `files`로 주면, 커밋이 여러 개인 PR에서는 줄 수가 학습 때와 달라질 수 있다.
3. **모델은 서버 시작할 때 한 번만 불러온다.** 요청마다 불러오면 느리다.

## 알려진 한계

- `repo_prior_prs`: 학습 때는 데이터셋 안에서 같은 저장소의 이전 AI PR 수를 셌다. 서버에서는 저장해 둔 과거 요청으로 세거나, 모르면 0을 넣는다. 0을 넣으면 실제보다 "처음 보는 저장소"처럼 계산된다.
- 별·포크 수: 학습 데이터는 데이터를 모은 시점(2026년 3월)의 값이다. 서버는 요청 시점 값을 받으므로 조금 차이가 날 수 있다.
- 에이전트 6종 말고는 예측하지 않는다.

## 나중에 (시간 나면)

- GitHub PR 주소만 받으면 정보를 자동으로 모으기: GitHub REST API로 PR 정보(`GET /repos/{owner}/{repo}/pulls/{number}`), 커밋 목록(`.../pulls/{number}/commits`), 커밋별 파일(`GET /repos/{owner}/{repo}/commits/{sha}`)을 받아 위 요청 형식으로 바꾸면 된다.

## 기존 Python 백엔드 초안 (2026-11-23)

Java/Spring Boot 연동 방향을 정하기 전에 Codex가 작성한 FastAPI+SQLite 초안이 `backend_app.py`에 있다. [실행 안내](README_BACKEND.md)에는 입력 검증, 선택 필드 `pr_number`/`created_at`을 이용한 중복 없는 이력 집계와 시간 측정 범위를 설명했다. [블로그용 자료](BACKEND_REPORT.md)에는 해당 Python 초안을 Mac에서 실제 실행한 예제 응답, HTTP 시간과 화면 2장이 있다. 이 자료는 Java/Spring Boot 서버의 구현·실측 결과가 아니며, 위의 4코어 가상 환경 측정값과도 구분한다.
