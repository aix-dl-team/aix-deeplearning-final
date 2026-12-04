"""Verify a private supervisor/Java/R1/Redis stack; never use the default state or DB.

Run after bootJar: ./run_python.sh scripts/verify_supervisor.py
Only this invocation's supervisor and identity-checked descendants are signaled.
"""
from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
import uuid
from zoneinfo import ZoneInfo

import httpx

import local_stack
from supervise_stack import generation

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "code/backend/artifacts/supervisor_verification.json"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def control(state, timeout=40):
    with (state / "control.lock").open("a") as lock:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("private stack control lock did not become available")
                time.sleep(.05)
        yield


def process_field(pid, field):
    result = subprocess.run(["ps", "-p", str(pid), "-o", field + "="],
                            capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def verify_record(item, supervisor, state, require_parent=True):
    """Validate the private generation, birth and recorded/actual command before any signal."""
    require(item in local_stack.load_state(), "process record changed")
    require(local_stack.owned_alive(item), "PID birth changed or process exited")
    command = item["command"]
    actual = process_field(item["pid"], "command")
    if item["name"] == "java":
        require(command[1:] == ["-jar", str(state / "application.jar")], "Java does not use the private JAR snapshot")
        require(actual.endswith(" ".join(command[1:])), "actual Java command changed")
    elif item["name"] == "model":
        require(command[0] == str(ROOT / "run_python.sh") and "model_server:app" in command,
                "unexpected model executable")
        require(actual.endswith(" ".join(command[1:])), "actual model command changed")
    elif item["name"] == "redis":
        require(command[0] == str(ROOT / ".runtime/redis/bin/redis-server"), "unexpected Redis executable")
        port = command[command.index("--port") + 1]
        require("redis-server" in actual and ":" + port in actual, "actual Redis command changed")
    else:
        raise AssertionError("unexpected managed process")
    if require_parent:
        require(supervisor.poll() is None, "supervisor exited")
        require(process_field(item["pid"], "ppid") == str(supervisor.pid), "process is not a child of this supervisor")
    require(local_stack.owned_alive(item), "process identity changed during inspection")


def main():
    directory = ROOT / ".runtime" / ("supervisor-audit-" + uuid.uuid4().hex[:12])
    state = directory / "stack"
    state.mkdir(parents=True)
    # These assignments affect this audit process only; the default .runtime/stack is never used.
    local_stack.STATE = state
    local_stack.PID_FILE = state / "processes.json"
    jar = ROOT / "code/backend/build/libs/pr-merge-backend-0.0.1-SNAPSHOT.jar"
    report = {"result": "RUNNING", "started_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(),
              "runtime_directory": str(directory.relative_to(ROOT)), "state_directory": str(state.relative_to(ROOT)),
              "scope": "private supervisor, actual Java/R1/Redis, private durable H2; no default stack/DB",
              "cases": []}
    supervisor = None
    observed = {}
    client = httpx.Client(timeout=8, trust_env=False)
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("SPRING_", "SERVER_", "MODEL_", "CACHE_", "REDIS_", "APP_"))
                   and key not in {"DB_URL", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "PR_API_MODEL_DIR",
                                   "MAX_IN_FLIGHT", "MAX_REQUEST_BYTES", "REQUEST_BUDGET_MS"}}
    environment["DB_URL"] = f"jdbc:h2:file:{directory}/prmerge;DB_CLOSE_ON_EXIT=FALSE;LOCK_TIMEOUT=1000;WRITE_DELAY=0"
    environment["REQUEST_BUDGET_MS"] = "8000"
    sample = json.loads((ROOT / "code/api/example_request.json").read_text())
    key = "supervisor:" + uuid.uuid4().hex

    def case(name, action):
        row = {"name": name, "result": "RUNNING"}
        report["cases"].append(row)
        started = time.monotonic()
        try:
            row["evidence"] = action()
            row["result"] = "PASS"
            print("PASS " + name, flush=True)
        except Exception as error:
            row.update(result="FAIL", error=str(error))
            raise
        finally:
            row["seconds"] = round(time.monotonic() - started, 3)

    def launch(index):
        with (directory / f"supervisor-{index}.log").open("ab") as output:
            return subprocess.Popen([str(ROOT / "run_python.sh"), str(ROOT / "scripts/supervise_stack.py"),
                "--skip-build", "--port", str(java_port), "--model-port", str(model_port),
                "--redis-port", str(redis_port), "--state-dir", str(state), "--interval", ".2",
                "--health-failures", "5"], cwd=ROOT, env=environment, stdout=output, stderr=subprocess.STDOUT,
                start_new_session=True)

    def ready_generation(previous=None):
        deadline = time.monotonic() + 70
        last_error = None
        while time.monotonic() < deadline:
            require(supervisor.poll() is None, "supervisor exited before recovery; inspect its private log")
            try:
                # Do not take control.lock before the watcher's first start has acquired it.
                # Empty/partial startup state is only observed, never locked or modified here.
                preliminary = local_stack.load_state()
                if len(preliminary) != 3 or (previous is not None and generation(preliminary) == generation(previous)):
                    time.sleep(.05)
                    continue
                with control(state, timeout=.15):
                    items = local_stack.load_state()
                    if len(items) != 3 or {item["name"] for item in items} != {"java", "model", "redis"}:
                        continue
                    if previous is not None and generation(items) == generation(previous):
                        continue
                    for item in items:
                        verify_record(item, supervisor, state)
                    require(file_hash(state / "application.jar") == original_hash, "JAR changed during supervisor audit")
                    for port, path in ((java_port, "/ready"), (model_port, "/ready")):
                        response = client.get(f"http://127.0.0.1:{port}{path}", timeout=.5)
                        require(response.status_code == 200, "private service is not ready")
                    for item in items:
                        observed[(item["pid"], item["birth"])] = item
                    return items
            except (RuntimeError, AssertionError, json.JSONDecodeError, OSError, httpx.HTTPError) as error:
                last_error = str(error)
                time.sleep(.05)
        raise RuntimeError("private supervisor did not reach a new healthy generation: " + str(last_error))

    def post(idempotency_key=key):
        response = client.post(api + "/predict", json=sample, headers={"Idempotency-Key": idempotency_key})
        require(response.status_code == 200, f"prediction failed: {response.status_code}: {response.text}")
        require(set(response.json()) == {"merge_probability", "model_version", "elapsed_ms"}, "public fields changed")
        require(response.json()["merge_probability"] == .9165, "actual R1 probability differs")
        request_id = response.headers["x-request-id"]
        saved = client.get(api + "/predictions/" + request_id)
        require(saved.status_code == 200 and saved.json()["request"] == sample, "durable request could not be read")
        require(len(saved.json()["features"]) == 17, "saved feature schema differs")
        return {"body": response.json(), "request_id": request_id, "cache": response.headers["x-cache"]}

    def history_ids():
        response = client.get(api + "/predictions?limit=100")
        require(response.status_code == 200, "history lookup failed")
        return {item["request_id"] for item in response.json()["items"]}

    def crash(name, before):
        with control(state):
            current = local_stack.load_state()
            require(generation(current) == generation(before), "generation changed before fault injection")
            item = next(item for item in current if item["name"] == name)
            verify_record(item, supervisor, state)
            os.kill(item["pid"], signal.SIGKILL)
        return ready_generation(before)

    def no_resurrection(items):
        require(local_stack.load_state() == [], "stopped stack still has process records")
        for item in items:
            require(not local_stack.owned_alive(item), "owned descendant survived shutdown")
        time.sleep(1.5)  # More than seven shortened watcher intervals.
        require(local_stack.load_state() == [], "an intentionally stopped stack was resurrected")
        for port in (java_port, model_port, redis_port):
            require(local_stack.free_port(port), "private port remains occupied after shutdown")

    try:
        require(jar.is_file() and (ROOT / ".runtime/redis/bin/redis-server").is_file(), "build bootJar/install native Redis first")
        original_hash = file_hash(jar)
        java_port, model_port, redis_port = available_port(), available_port(), available_port()
        require(len({java_port, model_port, redis_port}) == 3, "random port collision; retry")
        api = f"http://127.0.0.1:{java_port}"
        report["ports"] = {"java": java_port, "model": model_port, "redis": redis_port}
        report["jar_sha256"] = original_hash
        supervisor = launch(1)
        current = ready_generation()
        baseline = None

        def baseline_case():
            nonlocal baseline
            baseline = post()
            before = history_ids()
            repeated = post()
            require(repeated["request_id"] == baseline["request_id"] and repeated["body"] == baseline["body"], "key replay changed its result")
            require(history_ids() == before, "same key produced another request log")
            require((directory / "prmerge.mv.db").is_file(), "private H2 file was not created")
            return {"supervisor_pid": supervisor.pid, "children": current, "prediction": baseline, "history_count": len(before)}
        case("private_real_stack_and_keyed_baseline", baseline_case)

        def java_crash():
            nonlocal current
            before, old = history_ids(), current
            current = crash("java", current)
            repeated = post()
            require(repeated["request_id"] == baseline["request_id"] and repeated["body"] == baseline["body"], "Java SIGKILL lost committed key replay")
            require(history_ids() == before, "Java crash replay produced a duplicate log")
            return {"before": {item["name"]: item["pid"] for item in old},
                    "after": {item["name"]: item["pid"] for item in current}, "same_request_id": repeated["request_id"],
                    "history_preserved": True}
        case("java_SIGKILL_auto_restart_and_durable_replay", java_crash)

        def model_crash():
            nonlocal current
            old = current
            current = crash("model", current)
            replay = post()
            require(replay["request_id"] == baseline["request_id"], "model crash lost durable key replay")
            fresh = post(key + ":new")
            require(fresh["request_id"] != baseline["request_id"] and fresh["cache"] == "MISS", "model recovery did not execute a fresh real prediction")
            return {"before": {item["name"]: item["pid"] for item in old},
                    "after": {item["name"]: item["pid"] for item in current}, "fresh_prediction": fresh}
        case("model_SIGKILL_auto_restart_and_fresh_inference", model_crash)

        def unresponsive_model():
            nonlocal current
            old = current
            with control(state):
                require(generation(local_stack.load_state()) == generation(old), "generation changed before model stall")
                item = next(item for item in old if item["name"] == "model")
                verify_record(item, supervisor, state)
                os.kill(item["pid"], signal.SIGSTOP)
            current = ready_generation(old)
            recovered = post(key + ":after-stall")
            require(recovered["cache"] == "MISS", "unresponsive model did not recover real inference")
            return {"before": {item["name"]: item["pid"] for item in old},
                    "after": {item["name"]: item["pid"] for item in current},
                    "fresh_prediction": recovered, "fault": "owned model alive but never answering health"}
        case("model_SIGSTOP_health_timeout_auto_restart", unresponsive_model)

        def external_stop():
            with control(state):
                require(generation(local_stack.load_state()) == generation(current), "generation changed before intentional stop")
                for item in current:
                    verify_record(item, supervisor, state)
                local_stack.stop()
            code = supervisor.wait(timeout=10)
            require(code == 0, "watcher did not honor the explicit external stop")
            no_resurrection(current)
            return {"watcher_exit": code, "state_empty": True, "no_resurrection_seconds": 1.5}
        case("intentional_external_stop_is_not_undone", external_stop)

        def graceful_signal():
            nonlocal supervisor, current
            supervisor = launch(2)
            current = ready_generation()
            replay = post()
            require(replay["request_id"] == baseline["request_id"], "fresh watcher lost persisted history")
            supervisor.send_signal(signal.SIGTERM)  # This Popen is a direct child of this audit.
            code = supervisor.wait(timeout=35)
            require(code == 0, "SIGTERM did not gracefully stop the watcher")
            no_resurrection(current)
            return {"watcher_exit": code, "children_stopped": True, "durable_request_id": replay["request_id"]}
        case("supervisor_SIGTERM_stops_only_its_private_children", graceful_signal)
        report["result"] = "PASS"
    except Exception as error:
        report.update(result="FAIL", error=str(error))
    finally:
        cleanup_errors = []
        if supervisor is not None and supervisor.poll() is None:
            supervisor.terminate()
            try:
                supervisor.wait(timeout=35)
            except subprocess.TimeoutExpired:
                supervisor.kill()
                supervisor.wait(timeout=5)
                cleanup_errors.append("private supervisor exceeded graceful shutdown and was killed")
        try:
            with control(state, timeout=5):
                for item in local_stack.load_state():
                    known = observed.get((item["pid"], item["birth"]))
                    require(known == item, "cleanup refuses an unobserved process record")
                    if local_stack.owned_alive(item):
                        verify_record(item, supervisor, state, require_parent=False)
                        os.kill(item["pid"], signal.SIGCONT)
                local_stack.stop()
                require(local_stack.load_state() == [], "private descendants remain after cleanup")
        except Exception as error:
            cleanup_errors.append(str(error))
        if cleanup_errors:
            report["cleanup_errors"] = cleanup_errors
            report["result"] = "FAIL"
        client.close()
        report["finished_at"] = datetime.now(ZoneInfo("Asia/Seoul")).isoformat()
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({"result": report["result"], "cases": len(report["cases"]), "report": str(REPORT),
                      "error": report.get("error"), "cleanup_errors": report.get("cleanup_errors")}, ensure_ascii=False), flush=True)
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
