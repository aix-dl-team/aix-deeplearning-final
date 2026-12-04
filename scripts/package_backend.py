"""PASS인 전체 검증 결과와 현재 소스를 대조한 뒤 팀 전달용 ZIP을 만든다."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import zipfile
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "code/backend/artifacts"
OUTPUT = ROOT.parent / "output/final_project_backend"


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def main():
    report = json.loads((ARTIFACTS / "project_verification.json").read_text())
    if report["result"] != "PASS":
        raise SystemExit("Run ./verify_project.sh successfully before packaging")
    if not report.get("tests_reexecuted"):
        raise SystemExit("A full ./verify_project.sh run is required for handoff; --skip-tests is not sufficient")
    for relative, expected in report["sha256"].items():
        path = ROOT / relative
        if not path.is_file() or digest(path) != expected:
            raise SystemExit("Changed since verification; run ./verify_project.sh again: " + relative)
    summary = {key: report[key] for key in ("result", "started_at", "finished_at", "tests_reexecuted", "java_tests",
               "python_tests", "python_test_groups", "shared_model_files_unchanged", "communication", "integration", "environment", "sha256", "fault_injection",
               "traffic_and_shutdown", "supervisor_recovery")}
    summary["scope"] = "Local HTTP and native Redis/H2 verification; not model-accuracy evaluation or production load testing"
    summary_path = ROOT / "code/backend/docs/verification-summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    files = set()
    for relative in ("README.md", "code/README.md", "index.md", ".gitignore", "pytest.ini", "compose.yaml",
                     "run_python.sh", "run_api.sh", "run_stack.sh", "stop_stack.sh", "verify_project.sh"):
        files.add(ROOT / relative)
    for directory in ("code/api", "code/backend", "tests", "scripts", "assets/backend"):
        for path in (ROOT / directory).rglob("*"):
            if path.is_file() and not any(part in {"__pycache__", ".gradle", "build", "data", "artifacts"}
                                          for part in path.relative_to(ROOT).parts):
                files.add(path)
    for name in ("project_verification.json", "stack_verification.json", "stack_no_cache.json", "python-tests.xml",
                 "communication_trace.log", "predict_cli.log", "java_tests.log", "python_tests.log", "pip_check.log",
                 "failure_verification.json", "fault_injection.log", "traffic_verification.json", "traffic_and_shutdown.log",
                 "supervisor_verification.json", "supervisor_recovery.log"):
        path = ARTIFACTS / name
        if path.exists():
            files.add(path)
    files.update((ROOT / "code/backend/build/test-results/test").glob("TEST-*.xml"))
    entries = [{"path": str(path.relative_to(ROOT)), "bytes": path.stat().st_size, "sha256": digest(path)}
               for path in sorted(files)]
    introduction = """# Java 백엔드 전달 묶음

팀 저장소의 최신 main을 clone한 뒤 그 루트에 이 묶음의 파일을 반영한다. 데이터셋·R3 실험 전체를 다시 묶은 파일이 아니다.

시작: code/backend/README.md
공동 계약: code/api/API_SPEC.md
최종 검증: code/backend/docs/verification-summary.json
전체 재검증: ./verify_project.sh
블로그 API 구현 부분: index.md 및 code/backend/docs/BACKEND_REPORT.md
발표용 짧은 데모: code/backend/docs/HANDOFF.md

환경은 새로 준비한다(Java21, Python3.11+, Python dependencies, Redis). .venv/OpenMP/Redis 네이티브 파일/실제 DB/실행 JAR/Git 기록은 포함하지 않는다. Gradle Wrapper·원본 R1 모델·코드·테스트·실제 검증 근거는 포함했다. Redis 없이 모델 연결만 확인하려면 ./run_stack.sh --no-cache를 사용한다.

GitHub URL 자동 수집·공용 배포·실제 머지 정답 수집은 이번 로컬 백엔드 범위 밖이다. 이전 aix_backend_handoff.zip은 Python 초안이며, aix_java_backend_handoff.zip이 Java 구성의 최신 묶음이다.
"""
    OUTPUT.mkdir(parents=True, exist_ok=True)
    target = OUTPUT / "aix_java_backend_handoff.zip"
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(files):
            archive.write(path, str(path.relative_to(ROOT)))
        archive.writestr("HANDOFF_README.md", introduction)
        archive.writestr("HANDOFF_CONTENTS.json", json.dumps(entries, ensure_ascii=False, indent=2))
    with zipfile.ZipFile(target) as archive:
        if archive.testzip() is not None:
            raise SystemExit("ZIP integrity check failed")
        for entry in entries:
            if hashlib.sha256(archive.read(entry["path"])).hexdigest() != entry["sha256"]:
                raise SystemExit("ZIP content hash mismatch: " + entry["path"])
        count = len(archive.namelist())
    manifest = {"created_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(), "path": str(target),
                "files": count, "bytes": target.stat().st_size, "sha256": digest(target),
                "verification_finished_at": report["finished_at"]}
    (OUTPUT / "java_handoff_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == "__main__":
    main()
