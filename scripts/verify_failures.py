"""격리한 Java·실모델·Redis에 장애를 주입하고 HTTP 계약·rollback·복구를 확인한다.

실행: ./run_python.sh scripts/verify_failures.py (먼저 Java bootJar 빌드 필요).
기본 스택/DB는 사용하지 않는다. 생성한 자식 프로세스와 임시 DB만 조작한다.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import threading
import time
import uuid
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "code/backend/artifacts/failure_verification.json"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Children:
    """Only signal unreaped subprocesses started by this invocation."""
    def __init__(self, directory):
        self.directory = directory
        self.processes = {}
        self.logs = {}
        self.sequence = 0

    def start(self, name, command, env, cwd=ROOT):
        self.sequence += 1
        log_path = self.directory / f"{name}-{self.sequence}.log"
        with log_path.open("ab") as log:
            child = subprocess.Popen([str(x) for x in command], cwd=cwd, env=env,
                                     stdout=log, stderr=subprocess.STDOUT)
        self.processes[name] = child
        self.logs[child.pid] = log_path
        return child

    def stop(self, name):
        child = self.processes.pop(name, None)
        if child is not None and child.poll() is None:
            child.send_signal(signal.SIGCONT)
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)

    def close(self):
        for name in reversed(list(self.processes)):
            self.stop(name)


class FaultProxy:
    """A loopback-only proxy; ordinary responses come from the actual R1 server."""
    def __init__(self, upstream):
        self.client = httpx.Client(base_url=upstream, timeout=3, trust_env=False)
        self.lock = threading.Lock()
        self.release = threading.Event()
        self.entered = threading.Event()
        self.set_mode("normal")
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                result = proxy.client.get(self.path)
                self.send(result.status_code, result.content)

            def do_POST(self):
                try:
                    self.handle_post()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    # Expected when the Java HTTP deadline cancels this response.
                    pass

            def send(self, status, body):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_post(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                with proxy.lock:
                    mode = proxy.mode
                    proxy.calls[self.path] = proxy.calls.get(self.path, 0) + 1
                    call = proxy.calls[self.path]
                    if mode == "hold_prepare_once" and self.path.endswith("prepare"):
                        proxy.mode = "normal"
                prepare = self.path.endswith("prepare")
                if mode == "delay_both":
                    time.sleep(.65)
                if mode == "hold_infer" and not prepare:
                    proxy.entered.set()
                    proxy.release.wait(timeout=4)
                if mode == "hold_prepare_once" and prepare:
                    proxy.entered.set()
                    proxy.release.wait(timeout=3)
                if mode == "headers_timeout" and prepare:
                    time.sleep(1.4)
                if mode == "body_timeout" and prepare:
                    self.send_response(200)
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    self.wfile.write(b'{"model_version":')
                    self.wfile.flush()
                    time.sleep(1.4)
                    self.close_connection = True
                    return
                if mode == "disconnect" and prepare:
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                if mode == "internal_500" and prepare:
                    self.send(500, b'{"error":{"code":"model_error","message":"SENSITIVE_INTERNAL_DETAIL"}}')
                    return
                if (mode == "prepare_busy" and prepare) or (mode == "infer_busy" and not prepare):
                    self.send(503, b'{"error":{"code":"model_busy","message":"busy"}}')
                    return
                if mode == "invalid_400" and prepare:
                    self.send(400, b'{"detail":"SENSITIVE_INTERNAL_DETAIL"}')
                    return
                if mode == "wrong_error_code" and prepare:
                    self.send(400, b'{"error":{"code":"model_error","message":"SENSITIVE_INTERNAL_DETAIL"}}')
                    return
                if mode == "infer_500" and not prepare:
                    self.send(500, b'{"error":{"code":"model_error","message":"SENSITIVE_INTERNAL_DETAIL"}}')
                    return
                if mode == "invalid_json" and prepare:
                    self.send(200, b'{oops')
                    return
                if mode == "invalid_utf8" and prepare:
                    self.send(200, b'\xff')
                    return
                if mode in {"version_once", "version_always"} and not prepare:
                    if mode == "version_always" or call == 1:
                        self.send(409, b'{"error":{"code":"model_version_mismatch","message":"retry"}}')
                        return
                result = proxy.client.post(self.path, content=raw, headers={"Content-Type": "application/json"})
                if result.status_code != 200:
                    self.send(result.status_code, result.content)
                    return
                data = result.json()
                if prepare and mode == "wrong_feature_name":
                    data["features"]["wrong_feature"] = data["features"].pop("stars")
                elif prepare and mode == "wrong_feature_type":
                    data["features"]["stars"] = "three"
                elif prepare and mode == "oversized_response":
                    self.send(200, b" " * (1024 * 1024 + 1) + result.content)
                    return
                elif not prepare and mode == "wrong_version":
                    data["model_version"] = "unexpected-version"
                elif not prepare and mode == "nan_probability":
                    data["merge_probability"] = float("nan")
                self.send(200, json.dumps(data).encode("utf-8"))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def set_mode(self, mode):
        with self.lock:
            self.mode = mode
            self.calls = {}
        self.entered.clear()
        self.release.clear()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.client.close()


def main():
    directory = ROOT / ".runtime" / ("failure-audit-" + uuid.uuid4().hex[:10])
    directory.mkdir(parents=True)
    report = {"result": "RUNNING", "started_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(),
              "scope": "isolated loopback Java, actual R1 Python, owned native Redis, disposable H2; not load testing",
              "runtime_directory": str(directory.relative_to(ROOT)), "cases": []}
    children = Children(directory)
    proxy = None
    # Test startup must not inherit a production datasource/config/profile or JVM -D overrides.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("SPRING_", "APP_", "SERVER_", "MODEL_", "CACHE_", "REDIS_"))
           and key not in {"DB_URL", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "PR_API_MODEL_DIR", "MAX_IN_FLIGHT", "MAX_REQUEST_BYTES", "REQUEST_BUDGET_MS"}}
    env["PR_API_MODEL_DIR"] = str(ROOT / "code/api")
    java_home = env.get("JAVA_HOME")
    if not java_home and Path("/usr/libexec/java_home").exists():
        java_home = subprocess.check_output(["/usr/libexec/java_home", "-v", "21"], text=True).strip()
    java = str(Path(java_home) / "bin/java") if java_home else "java"
    jar = ROOT / "code/backend/build/libs/pr-merge-backend-0.0.1-SNAPSHOT.jar"
    redis_server = ROOT / ".runtime/redis/bin/redis-server"
    redis_cli = ROOT / ".runtime/redis/bin/redis-cli"
    sample = json.loads((ROOT / "code/api/example_request.json").read_text())
    client = httpx.Client(timeout=6, trust_env=False)

    def case(name, action):
        start = time.monotonic()
        record = {"name": name, "result": "RUNNING"}
        report["cases"].append(record)
        try:
            record["evidence"] = action()
            record["result"] = "PASS"
            print("PASS " + name, flush=True)
        except Exception as exc:
            record.update(result="FAIL", error=str(exc))
            raise
        finally:
            record["seconds"] = round(time.monotonic() - start, 3)

    def wait_ready(port, child):
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            require(child.poll() is None, "owned child exited during startup")
            try:
                response = client.get(f"http://127.0.0.1:{port}/health", timeout=.5)
                startup_log = children.logs[child.pid].read_text(errors="replace")
                own_listener = (f"Tomcat started on port {port}" in startup_log
                                or f"Uvicorn running on http://127.0.0.1:{port}" in startup_log)
                if response.status_code == 200 and own_listener:
                    require(child.poll() is None, "owned child exited during readiness")
                    return
            except httpx.HTTPError:
                pass
            time.sleep(.05)
        raise RuntimeError("owned child readiness timeout")

    try:
        require(jar.is_file() and redis_server.is_file(), "build bootJar and install native Redis first")
        java_port, model_port, redis_port = available_port(), available_port(), available_port()
        require(len({java_port, model_port, redis_port}) == 3, "ephemeral port allocation collided; retry")
        model_command = [ROOT / "run_python.sh", "-m", "uvicorn", "--app-dir", ROOT / "code/api",
                         "model_server:app", "--host", "127.0.0.1", "--port", str(model_port)]
        model = children.start("model", model_command, env)
        wait_ready(model_port, model)
        model_url = f"http://127.0.0.1:{model_port}"
        proxy = FaultProxy(model_url)
        redis = children.start("redis", [redis_server, "--bind", "127.0.0.1", "--port", str(redis_port),
                                       "--save", "", "--appendonly", "no", "--maxmemory", "32mb",
                                       "--maxmemory-policy", "noeviction"], env)

        def redis_command(*command):
            require(redis.poll() is None, "owned Redis exited")
            args = [str(redis_cli), "-h", "127.0.0.1", "-p", str(redis_port), "--raw"]
            info = subprocess.check_output(args + ["INFO", "server"], text=True, timeout=2)
            require(f"process_id:{redis.pid}" in info.splitlines(), "refusing non-owned Redis port")
            return subprocess.check_output(args + list(command), text=True, timeout=2).strip()

        deadline = time.monotonic() + 5
        while True:
            try:
                require(redis_command("PING") == "PONG", "Redis PING failed")
                break
            except (AssertionError, subprocess.SubprocessError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.05)
        sql = directory / "fault-constraints.sql"
        sql.write_text("""
ALTER TABLE prediction_log ADD CONSTRAINT IF NOT EXISTS fault_log CHECK (repo_full_name <> 'faults/db-write');
ALTER TABLE observed_prs ADD CONSTRAINT IF NOT EXISTS fault_observe CHECK (repo_full_name <> 'faults/db-observe');
""")
        java_env = {**env, "SERVER_PORT": str(java_port), "SERVER_ADDRESS": "127.0.0.1",
                    "MODEL_BASE_URL": f"http://127.0.0.1:{proxy.server.server_port}", "MODEL_TIMEOUT_MS": "700",
                    "CACHE_ENABLED": "true", "CACHE_TTL_SECONDS": "60", "REDIS_HOST": "127.0.0.1",
                    "REDIS_PORT": str(redis_port),
                    "DB_URL": f"jdbc:h2:file:{directory}/prmerge;DB_CLOSE_ON_EXIT=FALSE;LOCK_TIMEOUT=180"}
        java_command = [java, "-jar", jar, "--spring.sql.init.data-locations=file:" + str(sql),
                        "--spring.datasource.url=" + java_env["DB_URL"],
                        "--spring.datasource.username=sa", "--spring.datasource.password=",
                        "--spring.sql.init.schema-locations=file:" + str(ROOT / "code/backend/src/main/resources/schema.sql")]
        api = f"http://127.0.0.1:{java_port}"
        server = children.start("java", java_command, java_env)
        wait_ready(java_port, server)
        report["ports"] = {"java": java_port, "model": model_port, "redis": redis_port}

        def history():
            response = client.get(api + "/predictions?limit=100")
            require(response.status_code == 200, "history HTTP failed")
            return {row["request_id"] for row in response.json()["items"]}

        def request(payload, expected=200):
            started = time.monotonic()
            response = client.post(api + "/predict", json=payload)
            elapsed = time.monotonic() - started
            require(response.status_code == expected, f"expected {expected}, got {response.status_code}: {response.text}")
            require(elapsed < 5, "request exceeded bounded completion allowance")
            if expected == 200:
                require(response.json()["merge_probability"] == .9165, "actual R1 prediction changed")
                saved = client.get(api + "/predictions/" + response.headers["x-request-id"])
                require(saved.status_code == 200, "success was not committed")
                evidence = {"status": 200, "cache": response.headers["x-cache"],
                            "prior": saved.json()["repo_prior_prs"], "key": saved.json()["cache_key"]}
            else:
                require(set(response.json()) == {"error"}, "error contract changed")
                require(response.json()["error"]["code"] == "model_error", "wrong server-error classification")
                require("x-request-id" not in response.headers, "failed request advertised persisted ID")
                require("SENSITIVE_INTERNAL_DETAIL" not in response.text, "internal model failure leaked")
                evidence = {"status": expected, "error": response.json()}
            evidence["http_ms"] = round(elapsed * 1000, 3)
            return evidence

        def reset_key(payload=sample):
            prepared = client.post(model_url + "/internal/prepare", json=payload)
            require(prepared.status_code == 200, "reference preparation failed")
            data = prepared.json()
            key = f'prmerge:v1:{data["model_version"]}:{data["feature_hash"]}'
            redis_command("DEL", key)
            return key

        def bootstrap():
            reset_key()
            first, second = request(sample), request(sample)
            require((first["cache"], second["cache"]) == ("MISS", "HIT"), "initial cache transition")
            return {"first": first, "second": second}

        case("real_R1_baseline_and_cache", bootstrap)
        raw_sample = json.dumps(sample).encode("utf-8")
        oversized_repo = deepcopy(sample)
        oversized_repo["repo"]["full_name"] = "a" * 1025
        for name, raw in (("malformed_json", b'{oops'), ("invalid_utf8", b'\xff'),
                          ("empty_body", b''), ("trailing_json_document", raw_sample + b'{}'),
                          ("repository_exceeds_DB_capacity", json.dumps(oversized_repo).encode("utf-8"))):
            def invalid_request(raw=raw):
                before = history()
                response = client.post(api + "/predict", content=raw, headers={"Content-Type": "application/json"})
                require(response.status_code == 400, f"bad input returned {response.status_code}: {response.text}")
                require(response.json()["error"]["code"] == "bad_request", "wrong input-error contract")
                require(history() == before, "invalid input was saved")
                return {"status": 400, "history_unchanged": True}
            case("request_" + name, invalid_request)
        for value in ("broken", "NaN", "Infinity", "-0.1", "1.1"):
            def corrupt(value=value):
                key = reset_key()
                redis_command("SET", key, value)
                repaired = request(sample)
                require(repaired["cache"] == "MISS", "corrupt cache was treated as HIT")
                require(request(sample)["cache"] == "HIT", "corrupt cache was not repaired")
                return repaired
            case("redis_corrupt_value_" + value, corrupt)

        def wrong_type():
            key = reset_key()
            redis_command("LPUSH", key, "wrong-type")
            bypass = request(sample)
            require(bypass["cache"] == "BYPASS", "wrong-type cache did not bypass")
            redis_command("DEL", key)
            time.sleep(2.15)
            require(request(sample)["cache"] == "MISS", "wrong-type recovery failed")
            return bypass
        case("redis_wrong_type_and_recovery", wrong_type)

        def out_of_memory():
            reset_key()
            redis_command("CONFIG", "SET", "maxmemory", "1")
            try:
                miss, bypass = request(sample), request(sample)
                require(miss["cache"] == "MISS" and bypass["cache"] == "BYPASS", "Redis SET failure did not bypass")
            finally:
                redis_command("CONFIG", "SET", "maxmemory", "32mb")
            time.sleep(2.15)
            require(request(sample)["cache"] == "MISS", "Redis write recovery failed")
            return {"write_failed_request": miss, "next": bypass}
        case("redis_write_rejected_and_recovery", out_of_memory)

        def stopped_redis():
            require(redis.poll() is None, "Redis already exited")
            redis.send_signal(signal.SIGSTOP)
            try:
                bypass = request(sample)
                require(bypass["cache"] == "BYPASS", "unresponsive Redis did not bypass")
            finally:
                if redis.poll() is None:
                    redis.send_signal(signal.SIGCONT)
            time.sleep(2.15)
            reset_key()
            require(request(sample)["cache"] == "MISS", "Redis stall recovery failed")
            return bypass
        case("redis_unresponsive_and_recovery", stopped_redis)

        for mode in ("internal_500", "invalid_400", "wrong_error_code", "invalid_json", "invalid_utf8", "disconnect",
                     "headers_timeout", "body_timeout", "wrong_feature_name", "wrong_feature_type",
                     "oversized_response", "wrong_version", "nan_probability", "version_always"):
            def model_fault(mode=mode):
                reset_key()
                before = history()
                proxy.set_mode(mode)
                try:
                    failed = request(sample, 500)
                    require(history() == before, "failed model request was persisted")
                    failed["model_calls"] = dict(proxy.calls)
                    if mode == "version_always":
                        require(proxy.calls == {"/internal/prepare": 2, "/internal/infer": 2}, "version retries were not bounded")
                    if mode in {"headers_timeout", "body_timeout"}:
                        require(failed["http_ms"] < 1200, "700ms model deadline did not cancel before the 1400ms fixture finished")
                finally:
                    proxy.set_mode("normal")
                require(request(sample)["status"] == 200, "model fault poisoned later requests")
                return failed
            case("model_" + mode + "_and_recovery", model_fault)

        def version_once():
            reset_key()
            proxy.set_mode("version_once")
            try:
                result = request(sample)
                require(proxy.calls == {"/internal/prepare": 2, "/internal/infer": 2}, "expected one version retry")
                result["model_calls"] = dict(proxy.calls)
                return result
            finally:
                proxy.set_mode("normal")
        case("model_version_retry_once", version_once)

        def warm_cache_model_failure():
            require(request(sample)["cache"] == "HIT", "warm cache fixture missing")
            before = history()
            proxy.set_mode("internal_500")
            try:
                failed = request(sample, 500)
                require(history() == before, "prepare failure with cache was persisted")
                require(proxy.calls == {"/internal/prepare": 1}, "prepare failure incorrectly attempted inference")
            finally:
                proxy.set_mode("normal")
            require(request(sample)["cache"] == "HIT", "warm cache recovery failed")
            return failed
        case("model_prepare_outage_with_warm_cache", warm_cache_model_failure)

        def simultaneous_failure():
            reset_key()
            before = history()
            proxy.set_mode("infer_500")
            require(redis.poll() is None, "Redis already exited")
            redis.send_signal(signal.SIGSTOP)
            try:
                failed = request(sample, 500)
                require(history() == before, "combined failure was persisted")
                require(proxy.calls == {"/internal/prepare": 1, "/internal/infer": 1}, "combined failure did not reach inference")
            finally:
                if redis.poll() is None:
                    redis.send_signal(signal.SIGCONT)
                proxy.set_mode("normal")
            time.sleep(2.15)
            reset_key()
            require(request(sample)["cache"] == "MISS" and request(sample)["cache"] == "HIT", "combined recovery failed")
            return failed
        case("redis_unresponsive_plus_model_inference_failure", simultaneous_failure)

        def identity(repo, number):
            payload = deepcopy(sample)
            payload["repo"]["full_name"] = repo
            payload["pr_number"] = number
            payload.pop("repo_prior_prs", None)
            return payload

        # Use the sample's explicit prior for its original probability; history-derived priors
        # below may change R1 probability and are checked separately instead.
        def identity_request(payload, expected=200):
            response = client.post(api + "/predict", json=payload)
            require(response.status_code == expected, f"identity request: {response.status_code}: {response.text}")
            if expected != 200:
                code = "model_error" if expected == 500 else "storage_unavailable"
                require(response.json()["error"]["code"] == code and "x-request-id" not in response.headers,
                        "DB failure did not return the common error contract")
                return {"status": expected}
            saved = client.get(api + "/predictions/" + response.headers["x-request-id"])
            require(saved.status_code == 200, "identity result not committed")
            return {"status": 200, "prior": saved.json()["repo_prior_prs"]}

        for repo in ("faults/db-write", "faults/db-observe"):
            def db_rejection(repo=repo):
                before = history()
                failed = identity_request(identity(repo, 1), 500)
                require(history() == before, "DB partial write survived rollback")
                return failed
            case(repo.replace("/", "_") + "_atomic_rollback", db_rejection)

        def lock_timeout():
            repo = "faults/lock"
            identity_request(identity(repo, 100))
            proxy.set_mode("hold_prepare_once")
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(identity_request, identity(repo, 1))
                try:
                    require(proxy.entered.wait(timeout=2), "first request did not hold repository lock")
                    failed = identity_request(identity(repo, 2), 503)
                finally:
                    proxy.release.set()
                require(first.result(timeout=5)["prior"] == 1, "lock holder did not complete")
            proxy.set_mode("normal")
            recovered = identity_request(identity(repo, 3))
            require(recovered["prior"] == 2, "timed-out request was counted or lock was not released")
            return {"timed_out": failed, "recovered": recovered}
        case("database_repository_lock_timeout_and_recovery", lock_timeout)

        def database_recovery():
            before = history()
            children.stop("java")
            sql.write_text("ALTER TABLE prediction_log DROP CONSTRAINT fault_log;\n"
                           "ALTER TABLE observed_prs DROP CONSTRAINT fault_observe;\n")
            server = children.start("java", java_command, java_env)
            wait_ready(java_port, server)
            require(history() == before, "file history did not survive restart")
            recovered = [identity_request(identity(repo, 2)) for repo in ("faults/db-write", "faults/db-observe")]
            require(all(row["prior"] == 0 for row in recovered), "failed observed PR survived rollback")
            return {"recovered": recovered, "persisted_history_count": len(before)}
        case("database_write_recovery_and_restart_persistence", database_recovery)

        def invalid_database_startup():
            children.stop("java")
            blocker = directory / "not-a-directory"
            blocker.write_text("owned fixture")
            bad_env = {**java_env, "DB_URL": f"jdbc:h2:file:{blocker}/prmerge;DB_CLOSE_ON_EXIT=FALSE"}
            child = children.start("bad_database", [java, "-jar", jar], bad_env)
            code = child.wait(timeout=35)
            require(code != 0, "invalid DB path did not fail startup")
            return {"exit_code": code, "fixture": "file used as parent directory"}
        case("database_invalid_path_fails_startup", invalid_database_startup)
        report["result"] = "PASS"
    except Exception as exc:
        report.update(result="FAIL", error=str(exc))
    finally:
        if proxy is not None:
            proxy.release.set()
        children.close()
        if proxy is not None:
            proxy.close()
        client.close()
        report["finished_at"] = datetime.now(ZoneInfo("Asia/Seoul")).isoformat()
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({"result": report["result"], "cases": len(report["cases"]),
                      "report": str(REPORT), "error": report.get("error")}, ensure_ascii=False), flush=True)
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
