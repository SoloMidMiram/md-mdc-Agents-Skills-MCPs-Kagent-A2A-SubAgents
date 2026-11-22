"""Exercise the deterministic patch replay over real loopback HTTP/SSE."""

import builtins
import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager, suppress

import pytest
from test_a2a_sdk_interop import ROOT
from test_a2a_sdk_transport import load_module

phase2a_stub = load_module("phase2a_stub", ROOT / "scripts/kagent/experiments/phase2a_stub.py")


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux process groups")
@pytest.mark.parametrize(
    ("case", "decision", "reason"),
    [
        ("valid", "ACCEPT", "correlated_schema_valid_artifact"),
        ("malformed", "REJECT", "artifact_schema"),
        ("wrong-task", "REJECT", "protocol_failure"),
    ],
)
def test_terminal_record_and_teardown(case, decision, reason):
    record = phase2a_stub.replay(case)
    assert record.decision == decision
    assert record.reason == reason
    assert record.evidence == "synthetic/non-qualified"
    assert record.worker_pid > 0
    assert record.process_group_gone is True
    assert record.worker_exit_code == 0
    with pytest.raises(ProcessLookupError):
        os.killpg(record.worker_pid, 0)
    assert record.request_id and record.message_id
    assert record.task_id == f"task-{record.message_id}"
    expected_artifact = None if case == "wrong-task" else f"patch-{record.message_id}"
    assert record.artifact_id == expected_artifact


def test_unsupported_backend_is_blocked_before_worker_start(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unsupported backend reached worker startup or dispatch")

    monkeypatch.setattr(phase2a_stub.socket, "socket", forbidden)
    monkeypatch.setattr(phase2a_stub.subprocess, "Popen", forbidden)
    monkeypatch.setattr(phase2a_stub, "dispatch", forbidden)
    with monkeypatch.context() as execution:
        execution.setattr(builtins, "exec", forbidden)
        execution.setattr(builtins, "eval", forbidden)
        execution.setattr(builtins, "compile", forbidden)
        record = phase2a_stub.replay("unsupported")
    assert record.decision == "BLOCKED"
    assert record.reason == "unsupported_backend"
    assert record.worker_pid is None
    assert record.request_id is None
    assert record.artifact_id is None


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux process groups")
def test_teardown_verification_failure_blocks_success(monkeypatch):
    finish = phase2a_stub.finish_worker

    def fail_verification(worker, record, interruption):
        assert record.decision == "ACCEPT"
        finish(worker, record, interruption)
        raise PermissionError("synthetic teardown verification failure")

    monkeypatch.setattr(phase2a_stub, "finish_worker", fail_verification)
    record = phase2a_stub.replay("valid")
    assert record.decision == "BLOCKED"
    assert record.reason == "worker_teardown_unverified"
    assert record.process_group_gone is False


# The shim wraps the real launch and SDK dispatch without adding production hooks.
CONTROLLER = r"""
import asyncio
import os
import runpy
import signal
import subprocess
import sys

script, phase, fd_text = sys.argv[1:]
sys.path.insert(0, os.path.dirname(script))
fd = int(fd_text)
stub = runpy.run_path(script)["main"].__globals__
spawn = subprocess.Popen
dispatch = stub["dispatch"]
finish = stub["finish_worker"]
register = signal.signal
terminate = stub["stop_group"]

def notify(message):
    os.write(fd, f"{message}\n".encode())

def barrier(message):
    notify(message)
    if not os.read(fd, 1):
        raise RuntimeError("test controller disconnected")

def watch_signals(signum, handler):
    if getattr(handler, "__self__", None).__class__ is stub["Interruption"]:
        def acknowledged(received, frame):
            handler(received, frame)
            notify(f"signal {received}")
        return register(signum, acknowledged)
    return register(signum, handler)

def launch(args, **kwargs):
    if phase != "normal-cleanup":
        worker = '''
import http.server, os, runpy, sys
script, listener, case, pipe, phase = sys.argv[1:]
reply = http.server.BaseHTTPRequestHandler.send_response
def hold(self, code, message=None):
    assert self.command == "POST" and code == 200
    if phase == "descendant":
        member = os.fork()
        if member == 0:
            import signal
            signal.pause()
            os._exit(0)
        os.write(int(pipe), f"member {member}\\n".encode())
    os.write(int(pipe), b"post\\n")
    os.read(int(pipe), 1)
    return reply(self, code, message)
http.server.BaseHTTPRequestHandler.send_response = hold
runpy.run_path(script)["serve_once"](int(listener), case)
'''
        args = [*args[:3], "-c", worker, args[3], *args[5:], fd_text, phase]
        kwargs["pass_fds"] += (fd,)
    child = spawn(args, **kwargs)
    notify(f"pid {child.pid}")
    if phase == "spawn":
        barrier("spawn")
    return child

async def observe_dispatch(endpoint, record, interruption):
    if phase in {"pre-dispatch", "repeated", "parent-failure"}:
        barrier("pre-dispatch")
    try:
        await dispatch(endpoint, record, interruption)
    except asyncio.CancelledError:
        if phase == "stalled":
            await asyncio.Event().wait()
        raise

def observe_cleanup(child, record, interruption):
    if phase == "normal-cleanup":
        child.wait(timeout=2)
        barrier("normal-cleanup")
    return finish(child, record, interruption)

def observe_termination(child, interruption):
    if phase == "repeated" and not interruption.group_signaled:
        barrier("termination")
    return terminate(child, interruption)

if phase == "descendant":
    import ctypes

    # Adopt the worker's test-only descendant to reap it even in a minimal PID namespace.
    assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER
    observe_worker = stub["observe_worker"]

    def reap_descendant(child, record):
        if child.poll() is not None:
            try:
                os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                pass
        return observe_worker(child, record)

    stub["observe_worker"] = reap_descendant

signal.signal = watch_signals
subprocess.Popen = launch
stub["dispatch"] = observe_dispatch
stub["finish_worker"] = observe_cleanup
stub["stop_group"] = observe_termination
sys.argv[:] = [script, "valid"]
code = stub["main"]()
assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
raise SystemExit(code)
"""


@contextmanager
def controller_probe(phase):
    parent, child = socket.socketpair()
    with parent, child:
        parent.settimeout(10)
        controller = subprocess.Popen(
            [
                sys.executable,
                "-c",
                CONTROLLER,
                str(ROOT / "scripts/kagent/experiments/phase2a_stub.py"),
                phase,
                str(child.fileno()),
            ],
            pass_fds=(child.fileno(),),
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        child.close()
        worker_pid = None
        with parent.makefile("r") as events:
            try:
                worker_event = events.readline()
                if not worker_event:
                    _, stderr = controller.communicate(timeout=5)
                    pytest.fail(f"controller exited before spawning worker: {stderr}")
                worker_pid = int(worker_event.removeprefix("pid "))
                yield controller, worker_pid, parent, events
            finally:
                if worker_pid is not None:
                    with suppress(ProcessLookupError):
                        os.killpg(worker_pid, signal.SIGKILL)
                if controller.poll() is None:
                    with suppress(ProcessLookupError):
                        controller.send_signal(signal.SIGTERM)
                    try:
                        parent.sendall(b"11")
                        controller.communicate(timeout=6)
                    except (OSError, subprocess.TimeoutExpired):
                        with suppress(ProcessLookupError):
                            os.killpg(controller.pid, signal.SIGKILL)
                controller.communicate(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux process groups")
@pytest.mark.parametrize(
    ("phase", "signum"),
    [
        *(
            (phase, signum)
            for phase in ("spawn", "pre-dispatch", "in-flight")
            for signum in (signal.SIGINT, signal.SIGTERM)
        ),
        ("normal-cleanup", signal.SIGTERM),
        ("repeated", signal.SIGINT),
        ("stalled", signal.SIGTERM),
        ("descendant", signal.SIGTERM),
    ],
)
def test_controller_interruption(phase, signum):
    with controller_probe(phase) as (controller, worker_pid, parent, events):
        worker_member = None
        if phase == "descendant":
            worker_member = int(events.readline().removeprefix("member "))
            assert os.getpgid(worker_member) == worker_pid
        in_flight = phase in {"in-flight", "stalled", "descendant"}
        expected = {
            "in-flight": "post",
            "stalled": "post",
            "descendant": "post",
            "normal-cleanup": "normal-cleanup",
            "spawn": "spawn",
        }.get(phase, "pre-dispatch")
        assert events.readline().strip() == expected
        started = time.monotonic()
        controller.send_signal(signum)
        assert events.readline().strip() == f"signal {signum.value}"
        if not in_flight:
            parent.sendall(b"1")
        if phase == "repeated":
            assert events.readline().strip() == "termination"
            controller.send_signal(signal.SIGTERM)
            assert events.readline().strip() == f"signal {signal.SIGTERM.value}"
            parent.sendall(b"1")
        stdout, stderr = controller.communicate(timeout=6)
        assert controller.returncode == 2, stderr
        elapsed = time.monotonic() - started
        assert elapsed < 6
        if phase == "stalled":
            assert elapsed >= 4.8
        assert events.read() == ""
        (line,) = stdout.splitlines()
        record = json.loads(line)
        assert record["decision"] == "BLOCKED"
        assert record["reason"] == "controller_interrupted"
        assert record["evidence"] == "synthetic/non-qualified"
        assert record["worker_pid"] == worker_pid
        assert record["worker_exit_code"] is not None
        assert record["process_group_gone"] is True
        assert not os.path.exists(f"/proc/{worker_pid}")
        if worker_member is not None:
            assert not os.path.exists(f"/proc/{worker_member}")
        with pytest.raises(ProcessLookupError):
            os.killpg(worker_pid, 0)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux process groups")
def test_probe_reaps_worker_on_parent_failure():
    with (
        pytest.raises(AssertionError, match="test failure"),
        controller_probe("parent-failure") as (controller, worker_pid, _, events),
    ):
        assert events.readline().strip() == "pre-dispatch"
        raise AssertionError("test failure")
    assert controller.poll() is not None
    with pytest.raises(ProcessLookupError):
        os.killpg(worker_pid, 0)


def test_interruption_preserves_unverified_teardown_evidence():
    interruption = phase2a_stub.Interruption()
    interruption.receive(signal.SIGTERM, None)
    deadline = interruption.deadline
    interruption.receive(signal.SIGINT, None)
    assert interruption.deadline == deadline
    record = phase2a_stub.TerminalRecord(
        decision="ACCEPT", worker_pid=123, worker_exit_code=0, process_group_gone=False
    )
    phase2a_stub.finalize_interruption(record, interruption)
    assert (record.decision, record.reason) == ("BLOCKED", "worker_teardown_unverified")
    assert record.worker_pid == 123
    assert record.worker_exit_code == 0
    assert record.process_group_gone is False


def test_signal_while_dispatch_loop_is_closed():
    import asyncio

    interruption = phase2a_stub.Interruption()
    loop = asyncio.new_event_loop()
    loop.close()
    interruption.waiter = (loop, asyncio.Event())
    interruption.receive(signal.SIGTERM, None)
    assert interruption.deadline is not None
