"""검증 도구의 제어 경계만 검사한다. 실제 스택·Redis·프로세스는 조작하지 않는다."""
import fcntl
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import verify_stack as verifier


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(verifier, "ROOT", tmp_path)
    monkeypatch.setattr(verifier.local_stack, "STATE", tmp_path / ".runtime/stack")
    monkeypatch.setattr(verifier.local_stack, "PID_FILE", tmp_path / ".runtime/stack/processes.json")
    # Any accidental real network/process operation in these tests fails immediately.
    monkeypatch.setattr(verifier.os, "kill", Mock(side_effect=AssertionError("real kill forbidden")))
    monkeypatch.setattr(verifier.subprocess, "check_output", Mock(side_effect=AssertionError("real CLI forbidden")))
    monkeypatch.setattr(verifier.local_stack, "spawn", Mock(side_effect=AssertionError("real spawn forbidden")))
    monkeypatch.setattr(verifier.local_stack, "owned_alive", Mock(return_value=True))
    return tmp_path


@pytest.mark.parametrize("arguments", [
    ["--port", "0"], ["--port", "-1"], ["--port", "65536"],
    ["--port", ""], ["--report", ""], ["--report", "   "],
    ["--report", "../outside.json"], ["--report", "report.txt"],
    ["--cache", "disabled", "--ttl-test"],
    ["--cache", "disabled", "--failure-checks"],
])
def test_invalid_options_fail_before_state_or_http_changes(isolated, monkeypatch, arguments):
    run = Mock()
    monkeypatch.setattr(verifier, "run_verification", run)
    with pytest.raises(SystemExit) as error:
        verifier.main(arguments)
    assert error.value.code == 2
    run.assert_not_called()
    assert not verifier.local_stack.STATE.exists()


def test_report_directory_and_file_parent_are_rejected(isolated):
    (isolated / "directory.json").mkdir()
    (isolated / "file").write_text("untouched")
    for report in ("directory.json", "file/report.json"):
        with pytest.raises(SystemExit):
            verifier.parse_args(["--report", report])
    assert (isolated / "file").read_text() == "untouched"


def test_nonblocking_lock_prevents_verification_without_touching_pid_file(isolated, monkeypatch):
    verifier.local_stack.STATE.mkdir(parents=True)
    verifier.local_stack.PID_FILE.write_text("sentinel")
    run = Mock()
    monkeypatch.setattr(verifier, "run_verification", run)
    with (verifier.local_stack.STATE / "control.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="already running"):
            verifier.main([])
    run.assert_not_called()
    assert verifier.local_stack.PID_FILE.read_text() == "sentinel"


def redis_item(root, pid=123):
    return {"name": "redis", "pid": pid, "birth": "same-start-time",
            "command": [str(root / ".runtime/redis/bin/redis-server"), "--port", "6380"]}


@pytest.mark.parametrize("problem", ["external", "stale", "wrong_executable", "port_replaced", "state_replaced"])
def test_redis_mutation_refuses_unowned_or_replaced_server(isolated, monkeypatch, problem):
    original = redis_item(isolated)
    current = redis_item(isolated)
    if problem == "wrong_executable":
        current["command"][0] = "/other/redis-server"
    if problem == "state_replaced":
        current["pid"] = 456
    monkeypatch.setattr(verifier.local_stack, "load_state", lambda: [] if problem == "external" else [current])
    verifier.local_stack.owned_alive.return_value = problem != "stale"
    output = Mock(return_value="process_id:456" if problem == "port_replaced" else "process_id:123")
    monkeypatch.setattr(verifier, "redis_output", output)
    with pytest.raises(AssertionError):
        verifier.redis_command(original, "DEL", "prmerge:v1:test:hash")
    assert not any(call.args[1:] == ("DEL", "prmerge:v1:test:hash") for call in output.call_args_list)


def test_owned_redis_identity_is_checked_before_each_mutation(isolated, monkeypatch):
    item = redis_item(isolated)
    monkeypatch.setattr(verifier.local_stack, "load_state", lambda: [item])
    output = Mock(side_effect=["process_id:123\r\nredis_version:8.4.8", "1"])
    monkeypatch.setattr(verifier, "redis_output", output)
    assert verifier.redis_command(item, "DEL", "prmerge:v1:test:hash") == "1"
    assert [call.args[1:] for call in output.call_args_list] == [
        ("INFO", "server"), ("DEL", "prmerge:v1:test:hash")]


def test_recovery_refuses_a_port_taken_by_another_server(isolated, monkeypatch):
    monkeypatch.setattr(verifier.local_stack, "load_state", lambda: [])
    monkeypatch.setattr(verifier.local_stack, "free_port", lambda port: False)
    with pytest.raises(AssertionError, match="port 6380 was taken"):
        verifier.resume_process(redis_item(isolated))
    verifier.local_stack.spawn.assert_not_called()


def test_recovery_detects_a_child_that_exited_immediately(isolated, monkeypatch):
    monkeypatch.setattr(verifier.local_stack, "load_state", lambda: [])
    monkeypatch.setattr(verifier.local_stack, "free_port", lambda port: True)
    verifier.local_stack.spawn.side_effect = None
    verifier.local_stack.spawn.return_value = SimpleNamespace(poll=lambda: 1)
    with pytest.raises(AssertionError, match="exited during recovery"):
        verifier.resume_process(redis_item(isolated))


def test_model_recovery_passes_its_process_to_health_wait(isolated, monkeypatch):
    item = {"name": "model", "pid": 123, "birth": "old",
            "command": [str(isolated / "run_python.sh"), "--port", "8001"]}
    monkeypatch.setattr(verifier.local_stack, "load_state", lambda: [])
    monkeypatch.setattr(verifier.local_stack, "free_port", lambda port: True)
    process = SimpleNamespace(poll=lambda: None)
    verifier.local_stack.spawn.side_effect = None
    verifier.local_stack.spawn.return_value = process
    wait = Mock()
    monkeypatch.setattr(verifier.local_stack, "wait_http", wait)
    verifier.resume_process(item)
    wait.assert_called_once_with(8001, process=process)


@pytest.fixture
def isolated_stack_start(monkeypatch, tmp_path):
    """Exercise launcher file lifecycles while forbidding real processes, sockets, or Gradle."""
    stack = verifier.local_stack
    backend = tmp_path / "code/backend"
    jar = backend / "build/libs/pr-merge-backend-0.0.1-SNAPSHOT.jar"
    jar.parent.mkdir(parents=True)
    jar.write_bytes(b"application version one")
    state = tmp_path / ".runtime/stack"
    state.mkdir(parents=True)
    monkeypatch.setattr(stack, "ROOT", tmp_path)
    monkeypatch.setattr(stack, "STATE", state)
    monkeypatch.setattr(stack, "PID_FILE", state / "processes.json")
    monkeypatch.setenv("JAVA_HOME", str(tmp_path / "jdk"))
    stop = Mock()
    monkeypatch.setattr(stack, "stop", stop)
    monkeypatch.setattr(stack, "load_state", Mock(return_value=[]))
    monkeypatch.setattr(stack, "owned_alive", Mock(return_value=False))
    monkeypatch.setattr(stack, "free_port", Mock(return_value=True))
    monkeypatch.setattr(stack, "wait_http", Mock())
    monkeypatch.setattr(stack.subprocess, "run", Mock(side_effect=AssertionError("real build forbidden")))
    monkeypatch.setattr(stack.subprocess, "check_output", Mock(side_effect=AssertionError("real CLI forbidden")))
    monkeypatch.setattr(stack.os, "kill", Mock(side_effect=AssertionError("real kill forbidden")))
    launches = []

    def fake_spawn(name, command, cwd, env, processes):
        launches.append({"name": name, "command": command, "cwd": cwd,
                         "jar_contents": Path(command[-1]).read_bytes() if name == "java" else None})
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setattr(stack, "spawn", fake_spawn)
    args = SimpleNamespace(port=8080, model_port=8001, redis_port=6380,
                           no_cache=True, external_redis=False, skip_build=True, ttl=60)
    return SimpleNamespace(stack=stack, jar=jar, snapshot=state / "application.jar",
                           backend=backend, launches=launches, stop=stop, args=args)


def test_launcher_uses_snapshot_that_survives_rewriting_build_jar(isolated_stack_start):
    setup = isolated_stack_start
    setup.stack.start(setup.args)
    launch = next(item for item in setup.launches if item["name"] == "java")
    assert launch["command"][-2:] == ["-jar", str(setup.snapshot)]
    assert launch["cwd"] == setup.backend  # H2의 상대 DB 위치는 유지한다.
    assert launch["jar_contents"] == b"application version one"
    setup.jar.write_bytes(b"Gradle rewrote the original JAR while Java is running")
    assert setup.snapshot.read_bytes() == b"application version one"


def test_new_start_refreshes_snapshot_after_previous_processes_stop(isolated_stack_start):
    setup = isolated_stack_start
    setup.stack.start(setup.args)
    setup.jar.write_bytes(b"application version two")
    setup.stack.start(setup.args)
    assert setup.stop.call_count == 2
    assert [item["jar_contents"] for item in setup.launches if item["name"] == "java"] == [
        b"application version one", b"application version two"]
    assert setup.snapshot.read_bytes() == b"application version two"


def test_still_running_previous_stack_keeps_snapshot_unchanged(isolated_stack_start):
    setup = isolated_stack_start
    setup.snapshot.write_bytes(b"in-use snapshot")
    setup.stack.load_state.return_value = [{"name": "java", "pid": 123}]
    setup.stack.owned_alive.return_value = True
    with pytest.raises(RuntimeError, match="still stopping"):
        setup.stack.start(setup.args)
    assert setup.snapshot.read_bytes() == b"in-use snapshot"
    assert setup.launches == []
    setup.stack.subprocess.run.assert_not_called()


def test_failed_build_does_not_replace_previous_snapshot(isolated_stack_start):
    setup = isolated_stack_start
    setup.snapshot.write_bytes(b"previous snapshot")
    setup.args.skip_build = False
    setup.stack.subprocess.run.side_effect = subprocess.CalledProcessError(1, ["gradlew", "bootJar"])
    with pytest.raises(subprocess.CalledProcessError):
        setup.stack.start(setup.args)
    assert setup.snapshot.read_bytes() == b"previous snapshot"
    assert setup.launches == []


def test_missing_build_jar_never_falls_back_to_stale_snapshot(isolated_stack_start):
    setup = isolated_stack_start
    setup.snapshot.write_bytes(b"previous snapshot")
    setup.jar.unlink()
    with pytest.raises(RuntimeError, match="JAR does not exist"):
        setup.stack.start(setup.args)
    assert setup.snapshot.read_bytes() == b"previous snapshot"
    assert setup.launches == []


def test_copy_failure_preserves_snapshot_and_cleans_up_new_processes(isolated_stack_start, monkeypatch):
    setup = isolated_stack_start
    setup.snapshot.write_bytes(b"previous snapshot")

    def partial_copy(source, target):
        target.write_bytes(b"incomplete new JAR")
        raise OSError("disk full")

    monkeypatch.setattr(setup.stack.shutil, "copy2", partial_copy)
    with pytest.raises(OSError, match="disk full"):
        setup.stack.start(setup.args)
    assert setup.snapshot.read_bytes() == b"previous snapshot"
    assert list(setup.snapshot.parent.glob(".application-*.jar.tmp")) == []
    assert [item["name"] for item in setup.launches] == ["model"]
    assert setup.stop.call_count == 2  # 이전 스택 정리 + 이번에 시작한 모델 정리


def test_model_launcher_bounds_uvicorn_connections_and_shutdown(isolated_stack_start):
    setup = isolated_stack_start
    setup.stack.start(setup.args)
    command = next(item["command"] for item in setup.launches if item["name"] == "model")
    assert command[command.index("--limit-concurrency") + 1] == "16"
    assert command[command.index("--timeout-keep-alive") + 1] == "5"
    assert command[command.index("--timeout-graceful-shutdown") + 1] == "10"


@pytest.fixture
def isolated_stack_stop(monkeypatch, tmp_path):
    stack = verifier.local_stack
    state = tmp_path / "stack"
    state.mkdir()
    original = [{"name": name, "pid": pid, "birth": "owned"}
                for name, pid in (("redis", 100), ("model", 200), ("java", 300))]
    pid_file = state / "processes.json"
    pid_file.write_text(json.dumps(original))
    monkeypatch.setattr(stack, "STATE", state)
    monkeypatch.setattr(stack, "PID_FILE", pid_file)
    clock = [0.0]
    monkeypatch.setattr(stack.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(stack.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    killed = []
    alive = {100, 200, 300}
    monkeypatch.setattr(stack, "owned_alive", lambda item: item["pid"] in alive)
    return SimpleNamespace(stack=stack, original=original, clock=clock, killed=killed, alive=alive)


@pytest.mark.parametrize("blocked_name", ["java", "model"])
def test_stop_retains_dependency_order_when_shutdown_does_not_finish(isolated_stack_stop, monkeypatch, blocked_name):
    setup = isolated_stack_stop
    blocked = next(item["pid"] for item in setup.original if item["name"] == blocked_name)

    def terminate(pid, signum):
        setup.killed.append(pid)
        if pid != blocked:
            setup.alive.remove(pid)

    monkeypatch.setattr(setup.stack.os, "kill", terminate)
    setup.stack.stop()
    expected = setup.original if blocked_name == "java" else setup.original[:2]
    assert setup.stack.load_state() == expected
    assert setup.killed == ([300] if blocked_name == "java" else [300, 200])
    assert setup.clock[0] >= 20
    assert 100 in setup.alive  # Redis is not killed underneath a still-draining service.


def test_stop_allows_java_more_than_ten_seconds_before_stopping_dependencies(isolated_stack_stop, monkeypatch):
    setup = isolated_stack_stop
    events = []

    def owned(item):
        if item["pid"] == 300 and setup.clock[0] >= 15:
            setup.alive.discard(300)
        return item["pid"] in setup.alive

    def terminate(pid, signum):
        events.append((pid, setup.clock[0]))
        if pid != 300:
            setup.alive.remove(pid)

    monkeypatch.setattr(setup.stack, "owned_alive", owned)
    monkeypatch.setattr(setup.stack.os, "kill", terminate)
    setup.stack.stop()
    assert [pid for pid, _ in events] == [300, 200, 100]
    assert events[1][1] >= 15
    assert setup.stack.load_state() == []
