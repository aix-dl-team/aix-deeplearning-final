"""실행 중인 HTTP 서버에서 예제·오류·응답 시간을 실제로 확인하고 JSON을 저장한다."""
import argparse
from datetime import datetime
from importlib.metadata import version
import json
from pathlib import Path
import platform
import statistics
import time
from zoneinfo import ZoneInfo

import httpx

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--samples", type=int, default=30)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples는 1 이상이어야 합니다")
    output = HERE / "artifacts"
    output.mkdir(exist_ok=True)
    payload = json.loads((HERE / "example_request.json").read_text(encoding="utf-8"))

    with httpx.Client(base_url=args.base_url, timeout=30) as client:
        health = client.get("/health")
        health.raise_for_status()
        start = time.perf_counter()
        first = client.post("/predict", json=payload)
        first_http_ms = (time.perf_counter() - start) * 1000
        first.raise_for_status()
        assert first.json()["merge_probability"] == 0.9165
        for _ in range(5):
            client.post("/predict", json=payload).raise_for_status()
        http_times, model_times = [], []
        for _ in range(args.samples):
            start = time.perf_counter()
            response = client.post("/predict", json=payload)
            http_times.append((time.perf_counter() - start) * 1000)
            response.raise_for_status()
            model_times.append(response.json()["elapsed_ms"])
        errors = []
        cases = [(400, "missing-agent", {"commits": []}),
                 (422, "unknown-agent", {**payload, "agent": "unknown"}),
                 (422, "no-file-rows", {"agent": "Claude_Code", "commits": []})]
        for status, label, request in cases:
            response = client.post("/predict", json=request)
            assert response.status_code == status
            errors.append({"case": label, "status": status, "body": response.json()})

    def stats(values):
        ordered = sorted(values)
        # nearest-rank p95 (n=30では29番目)
        import math
        return {"median_ms": round(statistics.median(values), 3),
                "p95_ms": round(ordered[math.ceil(len(values) * 0.95) - 1], 3),
                "min_ms": round(min(values), 3), "max_ms": round(max(values), 3)}

    record = {
        "measured_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(),
        "base_url": args.base_url,
        "environment": {"python": platform.python_version(), "platform": platform.platform(),
                        "machine": platform.machine(),
                        "packages": {p: version(p) for p in ("xgboost", "scikit-learn", "pandas", "numpy", "fastapi", "uvicorn")}},
        "health": health.json(), "example_request": payload,
        "example_response": first.json(),
        "example_request_id": first.headers["X-Request-ID"],
        "first_http_ms": round(first_http_ms, 3),
        "benchmark": {"samples": args.samples, "warmup_requests": 5,
                      "mode": "sequential, local loopback, one Uvicorn worker",
                      "feature_and_inference": stats(model_times),
                      "http_end_to_end_with_storage": stats(http_times),
                      "model_samples_ms": model_times,
                      "http_samples_ms": [round(x, 3) for x in http_times]},
        "errors": errors,
        "notes": ["elapsed_ms excludes SQLite/history lookup and HTTP overhead.",
                  "HTTP timing includes the SQLite commit before the response.",
                  "No model training or full 2,989-PR parity rerun was performed."],
    }
    for name, value in (("http_verification.json", record), ("example_response.json", first.json())):
        (output / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(record, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
