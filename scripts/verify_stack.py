"""실행 중인 로컬 스택의 실제 HTTP·DB·Redis 연동 확인. 실행 근거를 JSON으로 저장한다."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import statistics
import subprocess
import time
import uuid

import httpx

import local_stack

ROOT = Path(__file__).resolve().parents[1]


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--cache", choices=["enabled", "disabled"], default="enabled")
    parser.add_argument("--ttl-test", action="store_true", help="TTL 1~5초로 시작한 스택에서 만료 확인")
    parser.add_argument("--failure-checks", action="store_true", help="이 스택의 Redis/모델 프로세스만 잠시 중지·복구")
    parser.add_argument("--report", default="code/backend/artifacts/stack_verification.json")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    if args.cache == "disabled" and (args.ttl_test or args.failure_checks):
        parser.error("--ttl-test and --failure-checks require --cache enabled")
    if not args.report.strip():
        parser.error("--report must be a non-empty JSON file path")
    target = (ROOT / args.report).resolve()
    if not target.is_relative_to(ROOT.resolve()) or target.suffix.lower() != ".json":
        parser.error("--report must be a .json file inside the project")
    if target.exists() and not target.is_file():
        parser.error("--report must name a file, not a directory")
    parent = target.parent
    while not parent.exists():
        parent = parent.parent
    if not parent.is_dir() or not os.access(parent, os.W_OK):
        parser.error("--report parent must be a writable directory")
    args.report = target
    return args


@contextmanager
def control_lock():
    """start/stop/verification must not mutate the process state concurrently."""
    local_stack.STATE.mkdir(parents=True, exist_ok=True)
    with (local_stack.STATE / "control.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another stack start/stop/verification command is already running") from exc
        yield


def owned_process(name):
    matches = [item for item in local_stack.load_state() if item["name"] == name]
    check(len(matches) == 1, f"one native owned {name} process is required; external Redis is not supported by this verifier")
    item = matches[0]
    expected = ROOT / (".runtime/redis/bin/redis-server" if name == "redis" else "run_python.sh")
    check(item.get("command") and item["command"][0] == str(expected), f"unexpected {name} executable")
    check(local_stack.owned_alive(item), f"owned {name} process identity changed")
    return item


def process_port(item):
    command = item["command"]
    check("--port" in command, "recorded process has no port")
    port = int(command[command.index("--port") + 1])
    check(1 <= port <= 65535, "recorded process has invalid port")
    return port


def redis_output(item, *command):
    cli = ROOT / ".runtime/redis/bin/redis-cli"
    return subprocess.check_output(
        [str(cli), "-h", "127.0.0.1", "-p", str(process_port(item)), "--raw", *command],
        text=True, timeout=3,
    ).strip()


def assert_owned_redis(item):
    current = owned_process("redis")
    check(all(current.get(key) == item.get(key) for key in ("pid", "birth", "command")),
          "recorded Redis identity changed")
    info = redis_output(current, "INFO", "server")
    fields = dict(line.split(":", 1) for line in info.splitlines()
                  if line and not line.startswith("#") and ":" in line)
    check(fields.get("process_id") == str(current["pid"]), "Redis port belongs to another process")
    check(local_stack.owned_alive(current), "Redis process identity changed during check")
    return current


def redis_command(item, *command):
    # Check the server behind the port again before each command, especially DEL.
    assert_owned_redis(item)
    return redis_output(item, *command)


def pause_process(item):
    if item["name"] == "redis":
        assert_owned_redis(item)
    else:
        current = owned_process(item["name"])
        check(all(current.get(key) == item.get(key) for key in ("pid", "birth", "command")),
              "process identity changed")
    check(local_stack.owned_alive(item), "process identity changed")
    try:
        os.kill(item["pid"], signal.SIGTERM)
    except ProcessLookupError as exc:
        raise RuntimeError("process exited before the failure check") from exc
    deadline = time.monotonic() + 10
    while local_stack.owned_alive(item) and time.monotonic() < deadline:
        time.sleep(0.05)
    check(not local_stack.owned_alive(item), f'{item["name"]} did not stop')
    state = [p for p in local_stack.load_state()
             if (p["pid"], p.get("birth")) != (item["pid"], item.get("birth"))]
    local_stack.PID_FILE.write_text(json.dumps(state, indent=2))


def resume_process(item):
    port = process_port(item)
    state = local_stack.load_state()
    check(not any(p["name"] == item["name"] and local_stack.owned_alive(p) for p in state),
          "another owned process already replaced the paused process")
    check(local_stack.free_port(port), f"port {port} was taken while the process was paused")
    process = local_stack.spawn(item["name"], item["command"], ROOT, os.environ.copy(), state)
    check(process.poll() is None, f'{item["name"]} exited during recovery')
    if item["name"] == "model":
        local_stack.wait_http(port, process=process)
    else:
        deadline = time.monotonic() + 10
        while local_stack.free_port(port) and time.monotonic() < deadline:
            check(process.poll() is None, "Redis exited during recovery")
            time.sleep(0.05)
        check(process.poll() is None and not local_stack.free_port(port), "Redis did not recover")
        recovered = owned_process("redis")
        check(recovered["pid"] == process.pid, "Redis recovery process was replaced")
        assert_owned_redis(recovered)
        check(redis_output(recovered, "PING") == "PONG", "Redis did not answer PING")


def run_verification(args):
    base = f"http://127.0.0.1:{args.port}"
    sample = json.loads((ROOT / "code/api/example_request.json").read_text())
    records = []
    run_id = uuid.uuid4().hex[:12]
    redis_item = None
    if args.cache == "enabled":
        redis_item = owned_process("redis")
        check((ROOT / ".runtime/redis/bin/redis-cli").is_file(), "native redis-cli is required")
        assert_owned_redis(redis_item)
    if args.failure_checks:
        owned_process("model")

    with httpx.Client(base_url=base, timeout=30) as client:
        def predict(payload, expected=200):
            start = time.perf_counter()
            response = client.post("/predict", json=payload)
            http_ms = round((time.perf_counter() - start) * 1000, 3)
            check(response.status_code == expected, f"HTTP {response.status_code}: {response.text}")
            record = {"status": response.status_code, "http_ms": http_ms, "body": response.json(),
                      "headers": {k: response.headers.get(k) for k in
                                  ("x-cache", "x-request-id", "x-processing-time-ms")}}
            records.append(record)
            if expected == 200:
                check(set(response.json()) == {"merge_probability", "model_version", "elapsed_ms"}, "public fields changed")
                check(0 <= response.json()["merge_probability"] <= 1, "invalid probability")
                saved = client.get("/predictions/" + response.headers["x-request-id"])
                check(saved.status_code == 200, "history not committed")
                record["saved"] = saved.json()
                check(len(saved.json()["features"]) == 17, "17 features must be saved")
                check(saved.json()["request"] == payload, "raw JSON changed")
                check(saved.json()["cache_status"] == response.headers["x-cache"], "cache log mismatch")
            else:
                check(set(response.json()) == {"error"}, "error envelope changed")
            return record

        first = predict(sample)
        check(first["body"]["merge_probability"] == 0.9165, "R1 sample mismatch")
        check(first["body"]["model_version"] == "r1-xgb-20260331", "model version mismatch")
        key = first["saved"]["cache_key"]
        if args.cache == "enabled":
            check(key.startswith("prmerge:v1:"), "unexpected cache key prefix")
            redis_command(redis_item, "DEL", key)  # 이 요청의 키만 삭제한다. 다른 키/DB는 지우지 않는다.
            miss, hit = predict(sample), predict(sample)
            check(miss["headers"]["x-cache"] == "MISS", "expected cache MISS")
            check(hit["headers"]["x-cache"] == "HIT", "expected cache HIT")
            if args.ttl_test:
                ttl = int(redis_command(redis_item, "PTTL", key))
                check(0 < ttl <= 5000, "start with --ttl 2 for bounded expiry check")
                time.sleep(ttl / 1000 + 0.15)
                check(predict(sample)["headers"]["x-cache"] == "MISS", "TTL did not expire")
        else:
            check(first["headers"]["x-cache"] == "BYPASS", "cache should be disabled")

        for bad, status in [({}, 400), ({**sample, "agent": "unknown"}, 422),
                            ({**sample, "commits": [{"files": []}]}, 422),
                            ({**sample, "repo_prior_prs": -1}, 400)]:
            predict(bad, status)
        nulls = deepcopy(sample)
        nulls.update(title=None, body=None, commits=None, files=[{"filename": None, "additions": None, "deletions": None}])
        nulls["repo"].update(stars=None, forks=None, language=None)
        saved = predict(nulls)["saved"]
        check(saved["features"]["additions"] is None and saved["features"]["deletions"] is None, "NULL lost")

        def with_identity(number, created_at=None):
            pr = deepcopy(sample)
            pr.pop("repo_prior_prs", None)
            pr["repo"]["full_name"] = f"verification/{run_id}"
            pr["pr_number"] = number
            if created_at:
                pr["created_at"] = created_at
            return pr

        check(predict(with_identity(1, "2026-01-01T00:00:00Z"))["saved"]["repo_prior_prs"] == 0, "first prior")
        second = with_identity(2, "2026-01-02T00:00:00Z")
        check(predict(second)["saved"]["repo_prior_prs"] == 1, "second prior")
        check(predict(second)["saved"]["repo_prior_prs"] == 1, "repeat PR counted itself")
        check(predict(with_identity(3, "2025-12-31T00:00:00Z"))["saved"]["repo_prior_prs"] == 0, "future leakage")
        explicit = with_identity(4)
        explicit["repo_prior_prs"] = 0
        check(predict(explicit)["saved"]["prior_source"] == "explicit", "explicit zero lost")

        def concurrent_request(number):
            pr = with_identity(number)
            pr["repo"]["full_name"] += "-concurrent"
            with httpx.Client(base_url=base, timeout=30) as thread_client:
                response = thread_client.post("/predict", json=pr)
                check(response.status_code == 200, "concurrent prediction failed: " + response.text)
                saved = thread_client.get("/predictions/" + response.headers["x-request-id"]).json()
                return saved["repo_prior_prs"]

        with ThreadPoolExecutor(max_workers=6) as pool:
            concurrent_priors = sorted(pool.map(concurrent_request, range(1, 7)))
        check(concurrent_priors == list(range(6)), "concurrent priors not serialized")

        failure_results = {}
        if args.failure_checks:
            check(args.cache == "enabled", "failure checks require enabled native Redis")
            item = owned_process("redis")
            pause_process(item)
            try:
                bypass = predict(sample)
                check(bypass["headers"]["x-cache"] == "BYPASS", "Redis failure did not bypass")
                check(bypass["body"]["merge_probability"] == 0.9165, "Redis outage changed prediction")
                failure_results["redis_unavailable"] = bypass
            finally:
                resume_process(item)
            time.sleep(2.1)  # Java의 Redis 실패 우회 기간이 지난 뒤 복구 확인
            check(predict(sample)["headers"]["x-cache"] == "MISS", "Redis recovery MISS")
            check(predict(sample)["headers"]["x-cache"] == "HIT", "Redis recovery HIT")

            item = owned_process("model")
            failed_pr = with_identity(1)
            failed_pr["repo"]["full_name"] += "-failed"
            pause_process(item)
            try:
                failed = predict(failed_pr, 500)
                check(failed["body"]["error"]["code"] == "model_error", "model error contract")
                failure_results["model_unavailable"] = failed
            finally:
                resume_process(item)
            failed_pr["pr_number"] = 2
            check(predict(failed_pr)["saved"]["repo_prior_prs"] == 0, "failed request observation did not rollback")

        # 한 워커·루프백·순차 반복의 관측값. 운영 성능/성능 향상 주장이 아니다.
        for _ in range(5):
            predict(sample)
        benchmark = [predict(sample) for _ in range(30)]
        timings = sorted(record["http_ms"] for record in benchmark)
        report = {"verified_at": datetime.now(timezone.utc).isoformat(), "run_id": run_id,
                  "base_url": base, "cache": args.cache, "ttl_test": args.ttl_test,
                  "concurrent_priors": concurrent_priors, "failure_checks": failure_results,
                  "benchmark": {"requests": 30, "http_median_ms": statistics.median(timings),
                                "http_p95_ms": timings[28],
                                "cache_statuses": sorted(set(r["headers"]["x-cache"] for r in benchmark)),
                                "scope": "macOS local loopback, sequential identical example, 5 warmups; not load test"},
                  "records": records}
        target = args.report
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({"result": "PASS", "report": str(target), "benchmark": report["benchmark"],
                          "concurrent_priors": concurrent_priors, "failure_checks": list(failure_results)}, ensure_ascii=False))


def main(argv=None):
    args = parse_args(argv)
    with control_lock():
        run_verification(args)


if __name__ == "__main__":
    main()
