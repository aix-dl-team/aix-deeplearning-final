# R1 예측 API 실행 안내

FastAPI 서버가 입력을 검증하고, 제공된 `pr_features.build_features()`로 피처 17개를 계산한 뒤 시작 시 한 번 로드한 R1 모델로 예측한다. 성공한 요청·피처·결과·모델 버전은 SQLite에 함께 저장한다.

기준 원본: `aix-dl-team/aix-deeplearning-final`의 `c02c61fa003b3854d2f5a627005bd4b9d0c437d3`. `predict.py`, `pr_features.py`, `model_r1.json`, `model_meta.json`은 수정하거나 재학습하지 않았다.

## 설치와 실행

저장소 루트에서 Python 3.12를 사용한다. 이번 실제 검증은 Python 3.12.14에서 했다.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r code/api/requirements-lock.txt
./run_python.sh code/api/predict.py code/api/example_request.json
./run_api.sh
```

원본의 빠른 설치 명령에는 빠진 의존성이 있다. `predict.py`가 `XGBClassifier`를 사용하므로 `scikit-learn`도 필요하다. 여기서는 requirements에 포함했다.

macOS에서는 XGBoost가 `libomp.dylib`를 필요로 한다. 일반적인 설치 방법은 `brew install libomp`다. 현재 검증 컴퓨터는 Homebrew가 없어 기존 수업용 conda 환경의 arm64 `libomp.dylib`를 **이 프로젝트의 `.venv/lib`에만** 복사해 사용했다. 두 실행 스크립트는 이 파일이 있을 때 해당 프로세스의 `DYLD_LIBRARY_PATH`에 추가한다. 이 로컬 런타임은 Git에 포함하지 않으며 다른 컴퓨터에서는 OpenMP를 별도로 설치한다. 모델·피처 코드를 고쳐서 해결한 것이 아니다.

- 서버: `http://127.0.0.1:8000`
- 대화형 API 문서: `http://127.0.0.1:8000/docs`
- 종료: 서버를 실행한 Terminal에서 `Ctrl+C`
- 다른 포트: `PORT=8001 ./run_api.sh`
- DB 경로 변경: `PR_API_DB_PATH=/absolute/path/predictions.sqlite3 ./run_api.sh`
- 기본 DB: `code/api/data/predictions.sqlite3` (Git 제외)

현재 범위는 로컬 실행이다. 공용 배포나 GitHub URL 자동 수집은 구현하지 않았다.

## 요청과 응답

```sh
curl -sS http://127.0.0.1:8000/health
curl -sS http://127.0.0.1:8000/predict \
  -H 'Content-Type: application/json' \
  --data-binary @code/api/example_request.json
```

입출력은 `API_SPEC.md`를 따른다. 예제의 실제 확률은 `0.9165`, 버전은 `r1-xgb-20260331`이다. `elapsed_ms`는 실행마다 변한다. 이 값은 **피처 계산+모델 추론** 시간이며 DB 이력 조회·저장·HTTP 시간은 제외한다. 성공 응답의 `X-Request-ID` 헤더로 DB의 `request_id`를 찾을 수 있다.

| 상태 | 오류 코드 | 처리 |
| --- | --- | --- |
| 400 | `bad_request` | 잘못된 JSON/UTF-8, 객체가 아닌 본문, 필수값 누락, 잘못된 타입·음수·SQLite 정수 범위 초과 |
| 422 | `invalid_pr` | 미지원 에이전트 또는 변경 파일 행이 전혀 없음 |
| 500 | `model_error` | 모델 추론 또는 결과 저장 실패. transaction을 롤백한다 |

오류 응답은 `{"error":{"code":"...","message":"..."}}`다. 파일별 추가·삭제 줄 수가 누락되거나 `null`이면 원본 함수의 결측값 처리에 맡긴다. 0으로 채우지 않는다. `commits`가 비어 있지 않으면 `files`보다 우선하며, `commits`가 없거나 비어 있으면 단일 커밋 대용인 `files`를 사용할 수 있다.

## repo_prior_prs 정책

1. 요청의 `repo_prior_prs`가 숫자로 주어지면 **0을 포함하여 그 값을 우선** 사용한다.
2. 없거나 `null`이면 `repo.full_name`과 `pr_number`가 둘 다 있을 때 저장한 성공 요청의 **서로 다른 PR**을 센다. 같은 PR 재예측은 현재 PR을 제외하고, 관측 이력도 한 번만 만든다. 저장소 이름은 공백을 제거하고 대소문자를 구분하지 않는다.
3. `created_at`도 주어지면 생성 시각을 UTC로 바꿔 해당 PR보다 **엄격히 이전**인 PR만 센다. 과거 이력의 생성 시각이 없으면 이 경로에서는 제외한다. `created_at`은 `2026-11-23T12:00:00+09:00` 또는 `2026-11-23T03:00:00Z` 같은 타임존 있는 문자열을 받는다.
4. `created_at`이 없으면 이미 관측한 고유 PR 수를 근사치로 사용한다. 저장소나 PR 번호가 없어 중복을 구분할 수 없으면 0이다.

이는 **데이터셋 전체/실제 GitHub의 과거 AI PR 수와 동일하지 않다.** 정확한 값을 알면 클라이언트가 제공하는 방법이 우선이다. DB에 `prior_source`(`explicit/history/default`)와 `prior_basis`(`client/created_at/observed_requests/unknown`)를 저장해 근거를 구분한다.

입력 확장 예:

```json
{"repo":{"full_name":"org/repo"},"pr_number":123,"created_at":"2026-11-23T12:00:00+09:00"}
```

이 예시는 이력 식별 필드만 보여 준다. 실제 요청에는 `agent`, `commits` 또는 `files`도 필요하다.

## 저장과 구조

- `backend_app.py`: lifespan 모델 로드, `/health`, `/predict`, 공통 오류 처리.
- `request_schema.py`: HTTP 입력 타입 검증. 피처 계산은 수행하지 않는다.
- `prediction_store.py`: SQLite transaction, 고유 PR 이력과 예측 로그.
- `predictions`: 원문 JSON, 실제 사용한 피처, 확률, 버전, 시간, 이력 계산 근거를 저장한다.
- `observed_prs`: 저장소+PR번호별 관측 이력. 동시 요청의 count→predict→save를 `BEGIN IMMEDIATE`로 직렬화한다.

성공 결과를 저장하지 못하면 성공 응답을 반환하지 않는다. `actual_result` 칸은 추후 실제 결과를 붙이기 위한 자리이며, 자동 수집이나 실제 서비스 정확도 측정은 이번 구현에 포함하지 않는다.

## 검증과 블로그 자료

```sh
./run_python.sh -m pytest -q
# 서버를 실행해 둔 별도 Terminal에서:
./run_python.sh code/api/smoke_api.py --samples 30
```

`pytest.ini`는 `tests/`만 수집한다. 기존 `test_pr_features.py`는 원본 대용량 데이터가 필요한 팀의 과거 학습 피처 대조 스크립트여서 이번 테스트에 포함하지 않는다. 2,989개 전체 대조나 모델 재학습은 이번에 수행하지 않았다.

- `BACKEND_REPORT.md`: 블로그에 옮길 문장, 예시 요청/응답, 실제 시간, 화면 2장.
- `artifacts/http_verification.json`: 로컬 HTTP 실측 30개 원자료 (Git 제외).
- `artifacts/predict_cli.txt`, `artifacts/pytest.txt`: 실제 실행 로그 (Git 제외).
- `requirements-lock.txt`: 실제 검증 환경의 전체 Python 패키지 버전.

구현 참고: [FastAPI lifespan](https://fastapi.tiangolo.com/advanced/events/), [FastAPI 공통 오류 처리](https://fastapi.tiangolo.com/tutorial/handling-errors/).
