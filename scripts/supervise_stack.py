"""Foreground local-stack watcher. Only this invocation's recorded child processes are managed.

Run from the repository root: ./run_python.sh scripts/supervise_stack.py --skip-build
SIGINT/SIGTERM requests a graceful stop. An external stop/start ends supervision instead of undoing it.
"""
from collections import deque
from contextlib import contextmanager
from copy import deepcopy
import argparse
import fcntl
import json
import math
from pathlib import Path
import signal
import threading
import time
import urllib.error
import urllib.request

import local_stack

ROOT = Path(__file__).resolve().parents[1]


class StateChanged(RuntimeError):
    """Another command owns the current generation; leave it untouched."""


class StopRequested(RuntimeError):
    pass


def generation(items):
    return tuple(sorted((item["name"], item["pid"], item["birth"], tuple(item["command"])) for item in items))


def emit(event, **details):
    print(json.dumps({"event": event, **details}, ensure_ascii=False), flush=True)


@contextmanager
def control_lock(stack=local_stack):
    with (stack.STATE / "control.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class RestartWindow:
    def __init__(self, limit=3, seconds=60):
        self.limit = limit
        self.seconds = seconds
        self.attempts = deque()

    def backoff(self, now):
        while self.attempts and now - self.attempts[0] >= self.seconds:
            self.attempts.popleft()
        if len(self.attempts) >= self.limit:
            return None
        return min(2 ** len(self.attempts), 4)

    def reserve(self, now):
        delay = self.backoff(now)
        if delay is None:
            return None
        self.attempts.append(now)
        return delay


class ChildRegistry:
    """Keep Popen handles and reap children while the imported helper waits for shutdown."""
    def __init__(self, stack=local_stack):
        self.stack = stack
        self.children = {}
        self.lock = threading.Lock()
        self.finished = threading.Event()

    def add(self, child, item):
        with self.lock:
            self.children[child.pid] = (child, generation([deepcopy(item)]))

    def matches(self, item):
        with self.lock:
            owned = self.children.get(item["pid"])
        return owned is not None and owned[1] == generation([item])

    def alive(self, item):
        with self.lock:
            owned = self.children.get(item["pid"])
        return (owned is not None and owned[1] == generation([item])
                and owned[0].poll() is None and self.stack.owned_alive(item))

    def send(self, item, sig):
        if not self.alive(item):
            return False
        with self.lock:
            child = self.children[item["pid"]][0]
        # Popen also polls before signaling, so an already reaped/reused PID is not signaled.
        child.send_signal(sig)
        return True

    def _reap(self):
        while not self.finished.wait(.05):
            with self.lock:
                children = [entry[0] for entry in self.children.values()]
            for child in children:
                child.poll()

    def __enter__(self):
        self.original_spawn = self.stack.spawn

        def tracked_spawn(name, command, cwd, env, state):
            child = self.original_spawn(name, command, cwd, env, state)
            item = next(item for item in state if item["pid"] == child.pid)
            self.add(child, item)
            return child

        self.stack.spawn = tracked_spawn
        self.thread = threading.Thread(target=self._reap, name="stack-child-reaper", daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_error):
        self.finished.set()
        self.thread.join(timeout=1)
        self.stack.spawn = self.original_spawn


def health(port, expected, path="/health"):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}{path}", timeout=.5) as response:
            body = response.read(4097)
            return response.status == 200 and len(body) <= 4096 and json.loads(body).get("status") == expected
    except (OSError, ValueError, AttributeError, urllib.error.HTTPError):
        return False


class StackSupervisor:
    def __init__(self, args, children, stop_event=None, stack=local_stack,
                 health_check=health, clock=time.monotonic, sleep=time.sleep):
        self.args = args
        self.stack = stack
        self.children = children
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self.health_check = health_check
        self.clock = clock
        self.sleep = sleep
        self.expected = None
        self.failures = {"java": 0, "model": 0}
        self.restarts = RestartWindow()

    def assert_generation(self):
        items = self.stack.load_state()
        if self.expected is None or not items or generation(items) != self.expected:
            raise StateChanged("recorded generation changed or was stopped externally")
        return items

    def accept_started(self):
        items = self.stack.load_state()
        names = {item["name"] for item in items}
        expected_names = {"java", "model"} | (set() if self.args.no_cache else {"redis"})
        if len(items) != len(expected_names) or names != expected_names or not all(self.children.matches(item) for item in items):
            raise RuntimeError("helper did not record exactly this watcher's child processes")
        self.expected = generation(items)
        self.failures = {"java": 0, "model": 0}
        emit("started", pids={item["name"]: item["pid"] for item in items})

    def inspect(self):
        items = self.assert_generation()
        for item in items:
            if not self.children.alive(item):
                return "process_exit:" + item["name"]
        # /ready can be temporarily false while native work is still running after caller cancellation.
        # Capacity pressure is not evidence that a live model process should be killed.
        for name, port, expected, path in (("java", self.args.port, "UP", "/health"),
                                           ("model", self.args.model_port, "ok", "/health")):
            self.failures[name] = 0 if self.health_check(port, expected, path) else self.failures[name] + 1
            if self.failures[name] >= self.args.health_failures:
                return "health_failed:" + name
        return None

    def _write_remaining(self, items):
        temporary = self.stack.PID_FILE.with_suffix(".json.watcher-tmp")
        temporary.write_text(json.dumps(items, indent=2))
        temporary.replace(self.stack.PID_FILE)

    def stop_for_restart(self):
        """One 20-second graceful budget; force only matching, still-owned children afterward."""
        original = self.assert_generation()
        deadline = self.clock() + 20
        for item in reversed(original):
            if self.stop_event.is_set():
                raise StopRequested()
            self.assert_generation()
            if not self.children.alive(item):
                continue
            self.children.send(item, signal.SIGCONT)
            self.children.send(item, signal.SIGTERM)
            while self.children.alive(item) and self.clock() < deadline:
                if self.stop_event.is_set():
                    raise StopRequested()
                self.sleep(.05)
            if self.children.alive(item):
                break  # Keep dependencies alive until the drain budget expires.
        remaining = [item for item in original if self.children.alive(item)]
        if remaining:
            self.assert_generation()
            if any(not self.children.matches(item) for item in remaining):
                raise StateChanged("remaining process identity changed; refusing forced recovery")
            for item in reversed(remaining):
                if self.stop_event.is_set():
                    raise StopRequested()
                self.assert_generation()
                if self.children.send(item, signal.SIGKILL):
                    emit("forced_owned_exit", name=item["name"], pid=item["pid"])
            deadline = self.clock() + 5
            while any(self.children.alive(item) for item in remaining) and self.clock() < deadline:
                self.sleep(.05)
        self.assert_generation()
        remaining = [item for item in original if self.children.alive(item)]
        self._write_remaining(remaining)
        if remaining:
            raise RuntimeError("owned children did not exit after bounded recovery shutdown")

    def restart(self):
        self.assert_generation()
        self.stop_for_restart()
        if self.stop_event.is_set():
            raise StopRequested()
        restart_args = deepcopy(self.args)
        restart_args.skip_build = True
        self.stack.start(restart_args)
        self.accept_started()

    def graceful_stop(self):
        self.assert_generation()
        self.stack.stop()
        if self.stack.load_state():
            emit("graceful_stop_incomplete", message="process records retained; no forced kill for user shutdown")
            return False
        emit("stopped")
        return True

    def shutdown_requested(self):
        while True:
            try:
                with control_lock(self.stack):
                    if not self.stack.load_state():
                        emit("stopped")
                        return 0
                    return 0 if self.graceful_stop() else 1
            except BlockingIOError:
                self.sleep(.05)

    def run(self):
        try:
            with control_lock(self.stack):
                self.stack.start(self.args)
                self.accept_started()
            while not self.stop_event.wait(self.args.interval):
                try:
                    with control_lock(self.stack):
                        reason = self.inspect()
                    if reason is None:
                        continue
                    delay = self.restarts.backoff(self.clock())
                    if delay is None:
                        emit("restart_limit", message="three restarts in sixty seconds; stopping supervision")
                        with control_lock(self.stack):
                            self.graceful_stop()
                        return 1
                    emit("restart_scheduled", reason=reason, backoff_seconds=delay)
                    if self.stop_event.wait(delay):
                        break
                    with control_lock(self.stack):
                        self.assert_generation()
                        # A busy control lock is not a restart. Count only admitted attempts.
                        if self.restarts.reserve(self.clock()) is None:
                            emit("restart_limit", message="three restarts in sixty seconds; stopping supervision")
                            self.graceful_stop()
                            return 1
                        self.restart()
                except BlockingIOError:
                    continue  # An explicit start/stop owns the state until its lock is released.
            # User signals never enter the forced recovery path.
            return self.shutdown_requested()
        except StopRequested:
            try:
                return self.shutdown_requested()
            except StateChanged as changed:
                emit("external_generation_change", message=str(changed))
                return 0
        except StateChanged as changed:
            emit("external_generation_change", message=str(changed))
            return 0
        except Exception as error:
            emit("supervision_failed", message=str(error))
            return 1


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--model-port", type=int, default=8001)
    parser.add_argument("--redis-port", type=int, default=6380)
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument("--health-failures", type=int, default=5)
    parser.add_argument("--state-dir", default=".runtime/stack")
    args = parser.parse_args(argv)
    ports = [args.port, args.model_port] + ([] if args.no_cache else [args.redis_port])
    if any(not 1 <= port <= 65535 for port in ports) or len(set(ports)) != len(ports):
        parser.error("ports must be distinct and between 1 and 65535")
    if not math.isfinite(args.interval) or not .05 <= args.interval <= 60:
        parser.error("--interval must be between 0.05 and 60 seconds")
    if not 1 <= args.health_failures <= 100:
        parser.error("--health-failures must be between 1 and 100")
    runtime = (ROOT / ".runtime").resolve()
    state = (ROOT / args.state_dir).resolve()
    if not runtime.is_relative_to(ROOT.resolve()) or state == runtime or not state.is_relative_to(runtime):
        parser.error("--state-dir must be a directory below the project's .runtime")
    if state.exists() and not state.is_dir():
        parser.error("--state-dir must be a directory")
    args.state_dir = state
    args.external_redis = False
    args.ttl = 60
    return args


def main(argv=None):
    args = parse_args(argv)
    local_stack.STATE = args.state_dir
    local_stack.PID_FILE = args.state_dir / "processes.json"
    args.state_dir.mkdir(parents=True, exist_ok=True)
    stop_event = threading.Event()
    previous = {sig: signal.signal(sig, lambda *_args: stop_event.set()) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        with (args.state_dir / "supervision.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                emit("supervision_refused", message="another watcher is supervising this state directory")
                return 1
            with ChildRegistry() as children:
                return StackSupervisor(args, children, stop_event).run()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    raise SystemExit(main())
