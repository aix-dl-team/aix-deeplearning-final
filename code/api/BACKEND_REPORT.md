# 예측 API 구현 및 확인 — 전성민

## 서버 구조 한 줄

**FastAPI가 PR JSON을 검증한 뒤 공통 피처 함수로 17개 피처를 만들고, 서버 시작 시 한 번 로드한 R1 모델로 추론하여 요청·피처·결과를 SQLite에 저장하고 JSON으로 반환한다.**

기존 R1 모델과 정하랑이 제공한 피처 함수를 그대로 사용했다. 백엔드 담당 범위는 요청 검증, 모델 연결, 결과 저장, 오류 처리와 API 측정이다. GitHub URL 자동 수집과 공용 배포는 후속 작업으로 둔다.

## 예시 요청

`POST /predict`, `Content-Type: application/json`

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

## 실제 응답과 처리 시간

2026년 11월 23일 16:04 KST, macOS 26.6 arm64 / Python 3.12.14 / XGBoost 3.2.0 / FastAPI 0.165.0 / Uvicorn 0.54.0의 로컬 서버에서 확인했다.

```json
{
  "merge_probability": 0.9165,
  "model_version": "r1-xgb-20260331",
  "elapsed_ms": 6.378
}
```

`elapsed_ms`는 피처 계산과 모델 추론에 걸린 시간이다. 위 첫 HTTP 요청은 클라이언트 기준 8.879ms였으며, 모델은 이미 서버 시작 시 로드되어 있었다. DB 이력 조회·저장과 HTTP 통신을 포함한 시간은 별도로 측정했다.

같은 예시로 워밍업 5회 후, 한 Uvicorn 워커에 **순차 요청 30회**를 보내 얻은 실제 결과는 다음과 같다.

| 측정 범위 | 중앙값 | p95 |
| --- | --- | --- |
| 피처 계산+모델 추론 | 1.885ms | 1.980ms |
| 클라이언트 HTTP 요청부터 응답 수신까지(DB 저장 포함) | 2.950ms | 3.115ms |

이는 같은 컴퓨터 안의 루프백 통신 측정이다. 인터넷 서비스 응답시간이나 대규모 동시 부하 성능을 의미하지 않는다. 캡처는 별도의 실제 요청으로 응답 시간이 표와 다를 수 있다. 기존 보고서의 4코어 가상 환경 3~7ms 측정과 이번 Mac 실측을 구분한다.

## 이력 및 오류 처리

`repo_prior_prs`는 요청에 제공된 값을 먼저 사용한다. 없으면 저장소 이름과 PR 번호로 저장된 서로 다른 PR 이력을 세며, 같은 PR의 반복 요청은 중복 계산하지 않는다. PR 생성 시각이 주어지면 그보다 이전인 이력만 센다. 이 값은 전체 GitHub 이력이 아닌 서버 관측값에 따른 근사치이며, 필요한 식별 정보가 없으면 0을 사용한다.

- 400: 필수 항목 누락 또는 잘못된 JSON/타입.
- 422: 미지원 에이전트 또는 파일 변경 정보 없음.
- 500: 모델 또는 저장 오류. 저장 중 실패하면 관련 이력도 롤백한다.

모델 파일과 공통 피처 함수는 수정하지 않았다. 예제의 `0.9165` 일치를 확인했으며, 학습 데이터 전체의 2,989개 피처 대조는 기존 팀 검증이고 이번에 다시 실행한 것은 아니다.

HTTP 상태·공통 오류 형식, 모델 1회 로딩, 피처/원문 저장, NULL 처리, 과거 PR 집계·중복 제외·UTC 비교, 동시 요청과 DB 실패 롤백을 포함한 자동 테스트 56개가 통과했다. 테스트 도구에서 `httpx` 사용에 대한 Starlette의 deprecation 경고 1건이 있었으며 실행 실패는 없었다.

## 실제 API 화면

정상 요청의 HTTP 200 응답:

![실제 Swagger 예측 응답](../../assets/backend/api-success.jpg)

미지원 에이전트 요청의 HTTP 422 응답:

![실제 Swagger 오류 응답](../../assets/backend/api-error-422.jpg)
