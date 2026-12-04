# 12월 1일 백엔드 인계와 데모

완료 범위는 **준비된 PR JSON을 받아 R1 머지 확률을 반환하는 Java 백엔드와 내부 모델 서버의 로컬 실행**이다. 최신 팀 main의 R3 결과를 함께 보존하고 블로그의 API 절을 실제 구현 상태로 반영했다. 12월 4일 추가한 트래픽 제한·응답 유실 시 재시도·종료/복구는 [장애 대응 가이드](TRAFFIC_RESILIENCE.md)를 참고한다.

## 실행과 검증

저장소 루트에서:

```sh
# 최초 환경 준비는 code/backend/README.md 참고
./run_stack.sh
curl -i http://127.0.0.1:8080/predict \
  -H 'Content-Type: application/json' \
  --data-binary @code/api/example_request.json

# Java/Python 전체 테스트부터 실제 장애·재시작 검증까지
./verify_project.sh
```

`verify_project.sh`는 기본 포트 8080/8001/6380과 프로젝트 전용 native Redis를 사용한다. 자신의 로컬 스택을 여러 차례 재시작하고 합성 요청을 H2에 남긴다. 마지막에는 기본 TTL 60초 스택을 실행해 둔다. 원문·피처·결과 기록은 재시작 전후에 유지돼야 한다.

실제 결과의 기준은 [검증 요약](verification-summary.json)이다. 상세 원자료는 `code/backend/artifacts/project_verification.json`, 내부 HTTP 접근 근거는 같은 폴더의 `communication_trace.log`에 있다. 저장된 성공 결과만 최종 ZIP에 묶으며, 현재 코드 해시가 검증 당시와 다르면 패키징을 중단한다.

## 짧은 API 데모 순서

1. [아키텍처](architecture.png)에서 Java가 접수·저장을, Python이 기존 피처·모델을 담당하는 경계를 보여 준다.
2. `http://127.0.0.1:8080/docs`의 `POST /predict`를 펼치고 제공 예제로 실행한다. 확률 `0.9165`와 모델 버전을 확인한다.
3. 같은 입력을 다시 실행해 `X-Cache: HIT`를 확인한다. 처음부터 캐시가 남아 있으면 첫 요청도 HIT일 수 있다. MISS부터 보여 주려면 데모 시작 전에 `./run_stack.sh --skip-build`로 프로젝트 스택을 재시작한다.
4. `X-Request-ID`로 `GET /predictions/{requestId}`를 조회해 원문과 피처 17개, 실제 사용한 이전 PR 수, 캐시 상태가 저장됐는지 보여 준다.
5. 에이전트를 `unknown`으로 바꾸면 422와 공통 오류 JSON이 나오는 것을 보여 준다. 원본 예제 파일은 유지하고 Swagger 입력 복사본만 바꾼다.

`elapsed_ms`는 피처 준비+실제 추론만 재며 HIT에서는 준비 시간만 남는다. 전체 HTTP 시간이 아니다. 캐시 HIT도 Python의 prepare 호출은 필요하다. `X-Processing-Time-Ms`는 Java 서비스 시작부터 DB 커밋 뒤까지다.

Redis 중단·모델 중단·TTL 만료는 전체 검증 명령에서 확인한다. 발표 중 임의의 다른 Redis나 서버 프로세스를 종료하지 않는다.

## 팀에 공유할 내용

> 백엔드는 Java/Spring Boot 외부 API와 Python 내부 R1 서버로 연결했습니다. 기존 모델·피처 계산 파일은 보존했고, H2 이력 저장과 이전 PR 수 집계, 선택 Redis 캐시를 붙였습니다. 실행은 저장소 루트의 run_stack.sh, 전체 검증은 verify_project.sh이며 예제 확률은 0.9165입니다. 공동 명세와 블로그 API 부분도 갱신했습니다. 자세한 실행 방법·검증 근거·캡처는 code/backend/README.md와 docs/BACKEND_REPORT.md에 있습니다.

위 문장은 공유용 초안이다. 이 작업에서 팀원에게 메시지를 자동 전송하거나 원격 사이트를 게시하지 않는다.

## 완료 범위 밖의 후속 작업

| 후속 항목 | 현재 경계 |
| --- | --- |
| GitHub URL 자동 수집 | 기존 명세의 선택 확장. 현재 API는 PR JSON을 받는다 |
| 실제 머지 결과 수집·운영 정확도 집계 | DB에 정답 칸만 마련했다. 학습 모델 AUC를 재평가한 것이 아니다 |
| 공용 배포·운영 부하 검증 | 로컬 실행·합성 요청 검증만 수행한다 |
| 캐시 스탬피드 전용 방어 | 캐시 키별 분산 잠금·요청 병합은 구현하지 않았다 |
| 최종 발표 영상·팀 공동 분석 | 팀 최종 블로그에서 별도로 마무리한다. API 데모는 위 순서를 사용할 수 있다 |
