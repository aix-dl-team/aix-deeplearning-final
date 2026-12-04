"""로컬 Java/Python/Redis 스택 실행. 이 스크립트가 만든 프로세스만 종료한다."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".runtime" / "stack"
PID_FILE = STATE / "processes.json"
STOP_TIMEOUT_SECONDS = 20


def process_birth(pid):
    result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def owned_alive(item):
    return bool(item.get("birth")) and process_birth(item["pid"]) == item["birth"]


def load_state():
    return json.loads(PID_FILE.read_text()) if PID_FILE.exists() else []


def stop():
    original = load_state()
    remaining = []
    for item in reversed(original):
        if not owned_alive(item):
            continue
        try:
            os.kill(item["pid"], signal.SIGTERM)
        except ProcessLookupError:
            continue  # identity 확인 직후 자연 종료한 경우도 정상 종료다.
        deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
        while owned_alive(item) and time.monotonic() < deadline:
            time.sleep(0.1)
        if owned_alive(item):
            print(f'{item["name"]} is still stopping (PID {item["pid"]})')
            # Java가 drain 중이면 모델/Redis를 먼저 내리지 않는다. 원래 순서를 보존해야
            # 다음 stop도 Java → 모델 → Redis 순서로 재시도한다.
            remaining = [candidate for candidate in original if owned_alive(candidate)]
            print("Dependent processes were left running; retry stop after the service drains.")
            break
        else:
            print(f'Stopped {item["name"]}')
    STATE.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(json.dumps(remaining))


def free_port(port):
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def wait_http(port, path="/health", process=None):
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"Server on {port} exited with {process.returncode}; inspect {STATE}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=1) as response:
                if response.status == 200:
                    if process is not None and process.poll() is not None:
                        raise RuntimeError(f"Server on {port} exited during startup; inspect {STATE}")
                    return
        except (OSError, ValueError):
            pass
        time.sleep(0.2)
    raise RuntimeError(f"Server on {port} did not start; inspect {STATE}")


def spawn(name, command, cwd, env, state):
    log = STATE / f"{name}.log"
    with log.open("ab") as output:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    item = {"name": name, "pid": process.pid, "birth": process_birth(process.pid),
            "command": [str(p) for p in command], "log": str(log)}
    state.append(item)
    PID_FILE.write_text(json.dumps(state, indent=2))
    return process


def snapshot_application(jar):
    """실행할 JAR는 Gradle이 재작성하는 build/libs와 다른 파일로 고정한다."""
    destination = STATE / "application.jar"
    with tempfile.NamedTemporaryFile(prefix=".application-", suffix=".jar.tmp", dir=STATE, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        shutil.copy2(jar, temporary)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def start(args):
    STATE.mkdir(parents=True, exist_ok=True)
    stop()
    if any(owned_alive(item) for item in load_state()):
        raise RuntimeError("Previous stack is still stopping; its process records were retained. Retry later.")
    for port in (args.port, args.model_port):
        if not free_port(port):
            raise RuntimeError(f"Port {port} is occupied by another process; it was not stopped.")
    env = os.environ.copy()
    if not env.get("JAVA_HOME") and Path("/usr/libexec/java_home").exists():
        env["JAVA_HOME"] = subprocess.check_output(
            ["/usr/libexec/java_home", "-v", "21"], text=True).strip()
    java = str(Path(env["JAVA_HOME"]) / "bin/java") if env.get("JAVA_HOME") else "java"
    backend = ROOT / "code/backend"
    (backend / "data").mkdir(exist_ok=True)
    jar = backend / "build/libs/pr-merge-backend-0.0.1-SNAPSHOT.jar"
    if not args.skip_build:
        subprocess.run([str(backend / "gradlew"), "--no-daemon", "bootJar"],
                       cwd=backend, env=env, check=True)
    if not jar.exists():
        raise RuntimeError("Java JAR does not exist. Run without --skip-build first.")
    processes = []
    try:
        if not args.no_cache and not args.external_redis:
            if not free_port(args.redis_port):
                raise RuntimeError(f"Redis port {args.redis_port} is occupied; use --external-redis deliberately.")
            redis = ROOT / ".runtime/redis/bin/redis-server"
            if not redis.exists():
                raise RuntimeError("Redis missing: run scripts/install_redis.py, use Docker + --external-redis, or --no-cache.")
            redis_process = spawn("redis", [str(redis), "--bind", "127.0.0.1", "--protected-mode", "yes",
                  "--port", str(args.redis_port), "--save", "", "--appendonly", "no",
                  "--maxmemory", "64mb", "--maxmemory-policy", "allkeys-lru"], ROOT, env, processes)
            deadline = time.monotonic() + 10
            while free_port(args.redis_port) and time.monotonic() < deadline:
                if redis_process.poll() is not None:
                    raise RuntimeError("Redis exited during startup; inspect redis.log")
                time.sleep(0.1)
            if free_port(args.redis_port):
                raise RuntimeError("Redis did not start; inspect redis.log")
        elif not args.no_cache and free_port(args.redis_port):
            raise RuntimeError("--external-redis was selected but Redis port is not listening")
        model_process = spawn("model", [str(ROOT / "run_python.sh"), "-m", "uvicorn", "--app-dir",
              str(ROOT / "code/api"), "model_server:app", "--host", "127.0.0.1",
              "--port", str(args.model_port), "--limit-concurrency", "16",
              "--timeout-keep-alive", "5", "--timeout-graceful-shutdown", "10"], ROOT, env, processes)
        wait_http(args.model_port, process=model_process)
        env.update({"SERVER_PORT": str(args.port), "SERVER_ADDRESS": "127.0.0.1",
                    "MODEL_BASE_URL": f"http://127.0.0.1:{args.model_port}",
                    "REDIS_HOST": "127.0.0.1", "REDIS_PORT": str(args.redis_port),
                    "CACHE_ENABLED": "false" if args.no_cache else "true",
                    "CACHE_TTL_SECONDS": str(args.ttl)})
        # start()는 이전 owned 프로세스 종료를 확인한 후에만 이 파일을 교체한다.
        # 실행 중 bootJar/clean이 build/libs를 바꿔도 Spring의 지연 클래스 로딩에는 영향이 없다.
        executable_jar = snapshot_application(jar)
        java_process = spawn("java", [java, "-jar", str(executable_jar)], backend, env, processes)
        wait_http(args.port, process=java_process)
        print(f"Java API: http://127.0.0.1:{args.port}/docs")
        print(f"Model API: http://127.0.0.1:{args.model_port}/docs")
        print(f"Cache: {'disabled' if args.no_cache else f'Redis {args.redis_port}, TTL {args.ttl}s'}")
        print(f"Logs: {STATE}")
    except Exception:
        stop()
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "stop", "status"])
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--model-port", type=int, default=8001)
    parser.add_argument("--redis-port", type=int, default=6380)
    parser.add_argument("--ttl", type=int, default=60)
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--external-redis", action="store_true")
    args = parser.parse_args()
    if args.action == "status":
        for item in load_state():
            print(item["name"], item["pid"], "running" if owned_alive(item) else "stopped")
        return
    if args.action == "start":
        ports = [args.port, args.model_port] + ([] if args.no_cache else [args.redis_port])
        if any(port < 1 or port > 65535 for port in ports):
            parser.error("ports must be between 1 and 65535")
        if len(set(ports)) != len(ports):
            parser.error("Java, model, and Redis ports must be different")
        if args.ttl < 1:
            parser.error("ttl must be positive")
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "control.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("another stack start/stop command is already running")
        if args.action == "start":
            start(args)
        else:
            stop()


if __name__ == "__main__":
    main()
