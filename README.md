# aix-deeplearning-final
AI+X 딥러닝 프로젝트

## Java / Spring Boot 백엔드

- [프로젝트 실행·리뷰 안내](code/backend/README.md)
- [아키텍처 그림](code/backend/docs/architecture.png)
- [블로그용 설명·실제 Java 연동 결과](code/backend/docs/BACKEND_REPORT.md)
- [코드 리뷰 순서](code/backend/docs/CODE_REVIEW.md) · [Redis 실습](code/backend/docs/REDIS_LAB.md)
- [12월 1일 인계·데모 순서](code/backend/docs/HANDOFF.md) · [최종 검증 요약](code/backend/docs/verification-summary.json)
- IntelliJ에서는 `code/backend`를 Gradle 프로젝트로 연다.

저장소 루트에서 `./run_stack.sh`로 Java(8080)·Python 모델(8001)·Redis(6380)를 실행하고 `./stop_stack.sh`로 종료한다. 환경 준비는 위 실행 안내에 있다. Redis 없이 시작하려면 `./run_stack.sh --no-cache`를 사용한다.

`./verify_project.sh`로 전체 테스트와 실제 통신·TTL·장애 복구·재시작 검증을 실행한다. PASS 후 `./run_python.sh scripts/package_backend.py`로 현재 코드와 검증 근거가 일치하는 전달용 ZIP을 만든다.

## 기존 Python 예측 API 초안

- [실행 안내](code/api/README_BACKEND.md)
- [블로그용 구현 설명과 실제 캡처](code/api/BACKEND_REPORT.md)
- 저장소 루트에서 `./run_api.sh`로 로컬 서버를 실행한다.
