"""Watcher safety with fake children and isolated PID state; no real stack or signals."""
from copy import deepcopy
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import signal
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import supervise_stack as watcher


class FakeChild:
    def __init__(self, pid, graceful=True):
        self.pid = pid
        self.running = True
        self.graceful = graceful
        self.signals = []
        self.polls = 0

    def poll(self):
        self.polls += 1
        return None if self.running else 0

    def send_signal(self, sig):
        self.signals.append(sig)
        if sig == signal.SIGKILL or sig == signal.SIGTERM and self.graceful:
            self.running = False


@pytest.fixture
def rig(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    stack = SimpleNamespace(STATE=state, PID_FILE=state / "processes.json")
    stack.load_state = lambda: json.loads(stack.PID_FILE.read_text())
    registry = watcher.ChildRegistry(stack)
    children = {}

    def install(offset=0, graceful=True):
        items = []
        for index, name in enumerate(("redis", "model", "java"), 1):
            pid = 100 + offset + index
            item = {"name": name, "pid": pid, "birth": "born-" + str(pid), "command": ["owned/" + name]}
            child = FakeChild(pid, graceful)
            children[pid] = child
            registry.add(child, item)
            items.append(item)
        stack.PID_FILE.write_text(json.dumps(items))
        return items

    initial = install()
    stack.owned_alive = lambda item: children[item["pid"]].running and item["birth"] == "born-" + str(item["pid"])
    stack.start = Mock()
    stack.stop = Mock(side_effect=lambda: stack.PID_FILE.write_text("[]"))
    stack.spawn = Mock(side_effect=AssertionError("real spawn forbidden"))
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    args = SimpleNamespace(port=18080, model_port=18001, redis_port=16380, no_cache=False,
                           skip_build=False, interval=2, health_failures=5, ttl=60, external_redis=False)
    health = Mock(return_value=True)
    supervisor = watcher.StackSupervisor(args, registry, stack=stack, health_check=health,
                                         clock=lambda: clock[0], sleep=sleep)
    supervisor.expected = watcher.generation(initial)
    return SimpleNamespace(stack=stack, registry=registry, children=children, install=install,
                           items=initial, clock=clock, supervisor=supervisor, health=health)


@pytest.mark.parametrize("change", ["empty", "pid", "birth", "command"])
def test_external_generation_change_exits_without_stopping_or_restarting(rig, change):
    class ExternalCommand:
        def wait(self, _seconds):
            items = deepcopy(rig.items)
            if change == "empty":
                items = []
            elif change == "pid":
                items[-1]["pid"] += 1000
            elif change == "birth":
                items[-1]["birth"] = "reused-pid"
            else:
                items[-1]["command"] = ["another-launch"]
            rig.stack.PID_FILE.write_text(json.dumps(items))
            return False

    rig.supervisor.stop_event = ExternalCommand()
    assert rig.supervisor.run() == 0
    rig.stack.start.assert_called_once()  # Initial launch only; external commands are never undone.
    rig.stack.stop.assert_not_called()
    assert all(not child.signals for child in rig.children.values())


def test_dead_owned_process_is_detected_without_waiting_for_health_threshold(rig):
    rig.children[rig.items[1]["pid"]].running = False
    assert rig.supervisor.inspect() == "process_exit:model"
    rig.health.assert_not_called()


def test_health_requires_consecutive_failures(rig):
    rig.health.side_effect = lambda port, expected, path: port != rig.supervisor.args.model_port
    for _ in range(4):
        assert rig.supervisor.inspect() is None
    rig.health.return_value = True
    rig.health.side_effect = None
    assert rig.supervisor.inspect() is None  # A healthy sample resets the streak.
    rig.health.side_effect = lambda port, expected, path: port != rig.supervisor.args.model_port
    for _ in range(4):
        assert rig.supervisor.inspect() is None
    assert rig.supervisor.inspect() == "health_failed:model"
    assert any(call.args == (18001, "ok", "/health") for call in rig.health.call_args_list)
    assert any(call.args == (18080, "UP", "/health") for call in rig.health.call_args_list)


def test_temporary_not_ready_capacity_does_not_restart_a_live_model(rig):
    def healthy_but_saturated(_port, _expected, path):
        return path == "/health"  # A hypothetical /ready probe would stay false.
    rig.health.side_effect = healthy_but_saturated
    for _ in range(10):
        assert rig.supervisor.inspect() is None
    rig.stack.start.assert_not_called()
    assert all(not child.signals for child in rig.children.values())


def test_restart_window_limits_attempts_and_expires_the_rolling_window():
    window = watcher.RestartWindow()
    assert [window.reserve(0) for _ in range(4)] == [1, 2, 4, None]
    assert window.reserve(59.99) is None
    assert window.reserve(60) == 1


def test_control_lock_contention_does_not_consume_a_restart_attempt(rig, monkeypatch):
    rig.children[rig.items[1]["pid"]].running = False
    original_lock = watcher.control_lock
    entered = [0]

    @contextmanager
    def temporarily_busy(stack):
        entered[0] += 1
        if entered[0] == 3:  # Initial launch, inspection, then a competing control command.
            raise BlockingIOError("another command owns control")
        with original_lock(stack):
            yield

    def launch(_args):
        if rig.stack.start.call_count == 2:
            rig.install(offset=1000)

    class StopAfterOneRealRestart:
        def wait(self, _seconds):
            return rig.stack.start.call_count >= 2
        def is_set(self):
            return False

    monkeypatch.setattr(watcher, "control_lock", temporarily_busy)
    rig.stack.start.side_effect = launch
    rig.supervisor.stop_event = StopAfterOneRealRestart()
    assert rig.supervisor.run() == 0
    assert rig.stack.start.call_count == 2
    assert len(rig.supervisor.restarts.attempts) == 1


def test_recovery_stops_only_owned_children_then_accepts_the_new_generation(rig):
    rig.stack.start.side_effect = lambda _args: rig.install(offset=1000)
    old = rig.supervisor.expected
    with watcher.control_lock(rig.stack):
        rig.supervisor.restart()
    assert rig.supervisor.expected != old
    assert rig.stack.start.call_args.args[0].skip_build is True
    for item in rig.items:
        assert rig.children[item["pid"]].signals == [signal.SIGCONT, signal.SIGTERM]


def test_forced_recovery_is_bounded_and_only_targets_matching_owned_children(rig):
    for child in rig.children.values():
        child.graceful = False
    with watcher.control_lock(rig.stack):
        rig.supervisor.stop_for_restart()
    assert 20 <= rig.clock[0] < 21
    assert rig.stack.load_state() == []
    assert all(signal.SIGKILL in child.signals for child in rig.children.values())


def test_generation_change_before_forced_kill_leaves_the_new_records_untouched(rig):
    for child in rig.children.values():
        child.graceful = False

    def external_change(seconds):
        rig.clock[0] += seconds
        if rig.clock[0] >= 20:
            changed = deepcopy(rig.items)
            changed[-1]["command"] = ["replacement-command"]
            rig.stack.PID_FILE.write_text(json.dumps(changed))

    rig.supervisor.sleep = external_change
    with pytest.raises(watcher.StateChanged):
        rig.supervisor.stop_for_restart()
    assert all(signal.SIGKILL not in child.signals for child in rig.children.values())
    assert rig.stack.load_state()[-1]["command"] == ["replacement-command"]


def test_reused_pid_or_changed_command_is_never_signaled(rig):
    original = rig.items[-1]
    changed = {**original, "birth": "another-start"}
    assert not rig.registry.send(changed, signal.SIGKILL)
    changed = {**original, "command": ["foreign-process"]}
    assert not rig.registry.send(changed, signal.SIGKILL)
    rig.children[original["pid"]].running = False
    assert not rig.registry.send(original, signal.SIGKILL)
    assert not rig.children[original["pid"]].signals


def test_user_stop_during_recovery_never_escalates_to_sigkill(rig):
    for child in rig.children.values():
        child.graceful = False

    def user_stop(seconds):
        rig.clock[0] += seconds
        rig.supervisor.stop_event.set()

    rig.supervisor.sleep = user_stop
    with pytest.raises(watcher.StopRequested):
        rig.supervisor.stop_for_restart()
    assert all(signal.SIGKILL not in child.signals for child in rig.children.values())
    assert rig.clock[0] < 1


def test_user_shutdown_uses_graceful_helper_and_keeps_unfinished_records(rig):
    rig.stack.stop.side_effect = None  # Simulate the helper retaining a draining process.
    assert rig.supervisor.shutdown_requested() == 1
    rig.stack.stop.assert_called_once()
    assert rig.stack.load_state() == rig.items
    assert all(not child.signals for child in rig.children.values())


def test_lifetime_lock_rejects_duplicate_watchers_before_start(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "ROOT", tmp_path)
    state = tmp_path / ".runtime/watch-test"
    state.mkdir(parents=True)
    start = Mock(side_effect=AssertionError("duplicate watcher must not start a stack"))
    monkeypatch.setattr(watcher.local_stack, "start", start)
    monkeypatch.setattr(watcher.local_stack, "STATE", state)
    monkeypatch.setattr(watcher.local_stack, "PID_FILE", state / "processes.json")
    with (state / "supervision.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert watcher.main(["--state-dir", str(state)]) == 1
    start.assert_not_called()


@pytest.mark.parametrize("arguments", [
    ["--port", "-1"], ["--model-port", "65536"], ["--redis-port", "8080"],
    ["--interval", "nan"], ["--interval", "inf"], ["--interval", "0"],
    ["--health-failures", "0"], ["--state-dir", "/tmp/outside-project"],
    ["--state-dir", ".runtime"], ["--state-dir", "../outside"],
])
def test_invalid_options_are_rejected_before_creating_state(tmp_path, monkeypatch, arguments):
    monkeypatch.setattr(watcher, "ROOT", tmp_path)
    with pytest.raises(SystemExit) as error:
        watcher.parse_args(arguments)
    assert error.value.code == 2
    assert not (tmp_path / ".runtime").exists()


def test_registry_reaps_only_captured_children_and_restores_the_helper(rig):
    stack = rig.stack
    original_spawn = stack.spawn
    child = FakeChild(777)
    item = {"name": "java", "pid": 777, "birth": "born-777", "command": ["owned/java"]}
    stack.spawn = lambda _name, _command, _cwd, _env, state: (state.append(item), child)[1]
    delegated_spawn = stack.spawn
    with watcher.ChildRegistry(stack) as children:
        state = []
        assert stack.spawn("java", item["command"], None, {}, state) is child
        assert children.matches(item)
        assert not children.matches({**item, "pid": 999})
        child.running = False
        assert children.finished.wait(.12) is False
        assert child.polls > 0
    assert stack.spawn is delegated_spawn
    stack.spawn = original_spawn
