"""검증 도구의 제어 경계만 검사한다. 실제 스택·Redis·프로세스는 조작하지 않는다."""
import fcntl
from pathlib import Path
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
