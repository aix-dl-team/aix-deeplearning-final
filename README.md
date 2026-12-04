# AI 코딩 에이전트 PR 머지 예측: 코드 표현에 따른 성능과 처리 비용 비교

한양대학교 AI+X 딥러닝 2026 가을 최종 프로젝트(Option A)다. AI 코딩 에이전트가 올린 PR이 머지될지 예측하면서, 코드를 얼마나 깊이 읽느냐(R0~R3)에 따라 성능과 처리 시간이 어떻게 달라지는지 비교했다.

- **블로그:** [aix-dl-team.github.io/aix-deeplearning-final](https://aix-dl-team.github.io/aix-deeplearning-final/) (이 저장소의 `index.md`)
- **발표 영상:** [https://youtu.be/tNz7cEBmwsI](https://youtu.be/tNz7cEBmwsI) (8분 26초)
- **데이터:** [AIDev-7.6M](https://huggingface.co/datasets/hao-li/AIDev-7.6M) 중 별 100개 넘는 저장소의 PR 361,296개(AIDev-pop, CC BY 4.0)

## 결과 한눈에 보기

| 표현 | 코드를 읽는 방법 | AUC (같은 표본) | PR 1,000개당 표현 만드는 시간 |
| --- | --- | --- | --- |
| R0 | 코드는 안 보고 겉정보만 | 0.680 | 0.025초 |
| R1 | 바뀐 코드를 숫자로 요약 | 0.719 | 0.055초 |
| R2 | 코드에 나온 단어 세기(TF-IDF) | 0.717 | 3.27초 |
| R3 | 딥러닝(CodeBERT)으로 코드 뜻 읽기 | 0.716 (Colab 실행에서 함께 돌린 R1은 0.720) | 12.8초 (T4 GPU) |

R1까지는 들인 만큼 좋아졌지만, R2와 R3는 시간을 훨씬 더 쓰고도 R1보다 나아지지 않았다. 자세한 내용과 한계는 블로그에 있다.

## 폴더 구성

| 폴더 | 내용 |
| --- | --- |
| `index.md`, `assets/`, `_config.yml` | 블로그 글과 그래프, 사이트 설정(GitHub Pages, Minimal Mistakes) |
| [`code/scripts/`](code/README.md) | 데이터 탐색, R0~R2 피처, 학습·평가, 그래프를 만드는 실험 코드와 실행 순서 |
| `code/results/` | 블로그 숫자의 출처인 결과 파일, R3 결과, 틀린 사례 분석 표 |
| `code/r3/` | R3(CodeBERT) 실험 노트북(Colab용)과 실행 가이드 |
| `code/api/` | API 명세, 학습과 같은 피처 함수, R1 모델, Java가 부르는 Python 모델 서버 |
| `code/backend/` | Java/Spring Boot 예측 API(입력 검사, H2 기록, Redis 캐시) |
| `scripts/`, `tests/`, `*.sh` | 예측 API 실행·검증 스크립트와 테스트 |

## 실행

- **실험 다시 하기:** [code/README.md](code/README.md)의 순서대로 실행한다.
- **예측 API:** 저장소 루트에서 `./run_stack.sh`로 Java(8080)·Python 모델(8001)·Redis(6380)를 실행하고 `./stop_stack.sh`로 끈다. Redis 없이 쓰려면 `./run_stack.sh --no-cache`. 환경 준비는 [code/backend/README.md](code/backend/README.md), 전체 검증은 `./verify_project.sh`.
- **장애 감시 실행:** 환경과 JAR를 준비한 뒤 `./run_python.sh scripts/supervise_stack.py --skip-build`를 foreground로 실행한다. 이 명령은 기존 로컬 스택을 재시작하며, 감시 중 프로세스 종료·지속적인 health 실패에 자동 복구한다. 종료는 Ctrl+C. 설정과 한계는 [장애 대응 가이드](code/backend/docs/TRAFFIC_RESILIENCE.md)를 참고한다.
- 백엔드 자료: [아키텍처 그림](code/backend/docs/architecture.png) · [구현·검증 보고](code/backend/docs/BACKEND_REPORT.md) · [코드 리뷰 순서](code/backend/docs/CODE_REVIEW.md) · [Redis 실습](code/backend/docs/REDIS_LAB.md) · [인계·데모 순서](code/backend/docs/HANDOFF.md) · [장애 대응](code/backend/docs/TRAFFIC_RESILIENCE.md) · [검증 요약](code/backend/docs/verification-summary.json)
- `code/api/backend_app.py`, [README_BACKEND.md](code/api/README_BACKEND.md), [BACKEND_REPORT.md](code/api/BACKEND_REPORT.md)는 Java 백엔드 이전의 Python+SQLite 초안 자료다(`./run_api.sh`).

## 예측 API 장애 대응과 검증

Java는 기본 동시 처리 8개·본문 1MiB·요청 예산 8초를 적용하고, 초과 요청이나 모델·DB의 일시 장애에는 유한 대기와 오류 응답을 사용한다. 같은 `Idempotency-Key`와 JSON을 재전송하면 H2에 저장된 최초 성공 결과·ID를 돌려줘 응답 유실 뒤 중복 저장을 막는다. 모델 장애 반복 호출 차단, Redis 장애 우회, 정상 종료 시 진행 중 요청 처리도 포함한다.

2026-12-04 전체 검증에서 Java **260개**, Python **263개**, 실제 통합 시나리오 **57개**(기존 HTTP 장애 36개·트래픽/종료 15개·자동 복구 6개)가 통과했다. [검증 요약](code/backend/docs/verification-summary.json)에 실행 근거가 있다. 단일 로컬 스택의 검증이며, 강제 종료 중 연결은 끊길 수 있어 같은 요청 키로 다시 확인한다. 자동 재시작은 위 감시기를 실행할 때 동작한다.

## 팀

| 이름 | 학과 | 역할 |
| --- | --- | --- |
| 강현빈 | 컴퓨터소프트웨어학부 | R3(CodeBERT 임베딩) 실험, 틀린 사례 분석, 발표 영상(녹음·발표) |
| 전성민 | 컴퓨터소프트웨어학부 | 예측 API 구현(Java/Spring Boot, Python 모델 서버 연결, H2·Redis, 테스트) |
| 정하랑 | 컴퓨터소프트웨어학부 | 데이터 수집·전처리, 데이터 탐색, R0~R2 실험, 피처 계산 함수, 블로그 작성 |
