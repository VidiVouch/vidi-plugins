"""A unit's process registry holds only children the run started in their own session; the barrier
stops exactly those, identified by pid, group and start time, and never anything else."""

import importlib.util
import json
import os
import signal
import subprocess
import sys

import pytest
from conftest import REPO

SCRIPT = REPO / "skills/deep-review/scripts/owned_processes.py"
SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]
# A session leader that starts a background sleeper in its own group, then exits as soon as stdin closes.
LEAVER = [
    sys.executable,
    "-c",
    "import subprocess, sys; subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL); sys.stdin.read()",
    *SLEEPER,
]

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")


def group_members(pgid):
    """Live pids in a process group, read independently of the module under test."""
    rows = subprocess.run(["ps", "-axo", "pid=,pgid=,stat="], capture_output=True, text=True).stdout.splitlines()
    return [int(pid) for pid, group, state in map(str.split, rows) if int(group) == pgid and not state.startswith("Z")]


def cli(*args, success=True):
    result = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True, timeout=30)
    if success:
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    assert result.returncode == 1 and not result.stdout and "Traceback" not in result.stderr
    return result.stderr


@pytest.fixture
def children():
    started, sessions = [], []

    def start(own_session=True, command=SLEEPER, **popen):
        child = subprocess.Popen(command, start_new_session=own_session, **popen)
        started.append(child)
        if own_session:
            sessions.append(child.pid)  # the child leads a group of its own, so its pid is that group's id
        return child

    yield start
    for child in started:
        if child.poll() is None:
            child.kill()
            child.wait()
    for pgid in sessions:  # members a leader left behind when a test failed before the barrier ran
        for pid in group_members(pgid):
            os.kill(pid, signal.SIGKILL)


def test_register_refuses_a_child_in_the_callers_own_group(tmp_path, children):
    registry = tmp_path / "processes.json"
    shared = children(own_session=False)  # same group as this test and the CLI it runs
    error = cli("register", "--registry", registry, "--pid", shared.pid, success=False)
    assert "shares the caller's process group" in error and not registry.exists()
    assert "no process" in cli("register", "--registry", registry, "--pid", 2**22 - 1, success=False)
    assert shared.poll() is None


def test_stop_ends_registered_sessions_and_leaves_everything_else(tmp_path, children):
    registry = tmp_path / "processes.json"
    owned, unrelated = children(), children()
    entry = cli("register", "--registry", registry, "--pid", owned.pid)
    assert entry["pgid"] == owned.pid and entry["started"]
    assert cli("register", "--registry", registry, "--pid", owned.pid) == entry  # idempotent
    assert json.loads(registry.read_text()) == [entry]
    report = cli("stop", "--registry", registry)
    assert [r["outcome"] for r in report] == ["stopped"]
    assert owned.wait(timeout=5) != 0 and unrelated.poll() is None
    assert cli("stop", "--registry", registry) == [{**entry, "outcome": "gone"}]
    assert cli("stop", "--registry", tmp_path / "missing.json") == []


def test_stop_refuses_group_members_a_finished_leader_left_behind(tmp_path, children):
    registry = tmp_path / "processes.json"
    leader = children(command=LEAVER, stdin=subprocess.PIPE)
    entry = cli("register", "--registry", registry, "--pid", leader.pid)
    leader.stdin.close()
    assert leader.wait(timeout=10) == 0  # the leader is gone before the barrier runs
    orphans = [pid for pid in group_members(leader.pid) if pid != leader.pid]
    assert orphans, "the leader should have left a sleeper in its group"
    assert cli("stop", "--registry", registry) == [{**entry, "outcome": "unverified"}]
    assert group_members(leader.pid) == orphans


def test_stop_skips_a_pid_that_now_belongs_to_another_process(tmp_path, children):
    registry = tmp_path / "processes.json"
    alive = children()
    entry = cli("register", "--registry", registry, "--pid", alive.pid)
    registry.write_text(json.dumps([{**entry, "started": "Thu  1 Jan 00:00:00 1970"}]))
    assert [r["outcome"] for r in cli("stop", "--registry", registry)] == ["reused"]
    assert alive.poll() is None  # the identity did not match, so the run did not own it
    registry.write_text("not json")
    assert "cannot read" in cli("stop", "--registry", registry, success=False)


@pytest.fixture
def mocked_processes(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("owned_processes_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    registry = tmp_path / "processes.json"
    entry = {"pid": 101, "pgid": 101, "started": "original generation"}
    registry.write_text(json.dumps([entry]))
    signals = []
    # Every signal is intercepted: fake PIDs must never touch real processes.
    monkeypatch.setattr(module.os, "killpg", lambda pgid, signum: signals.append((pgid, signum)))
    monkeypatch.setattr(module.os, "getpgrp", lambda: 999)
    return module, registry, entry, signals


def test_stop_refuses_reused_group_after_both_leaders_exited(mocked_processes, monkeypatch):
    module, registry, entry, signals = mocked_processes
    # The original group disappeared; its PGID was reused. The replacement leader
    # also exited, leaving unrelated live members and no leader PID to compare.
    monkeypatch.setattr(module, "inspect", lambda pid: None)
    monkeypatch.setattr(module, "members", lambda pgid: [202, 203])
    assert module.stop(registry, grace=0) == [{**entry, "outcome": "unverified"}]
    assert signals == []


@pytest.mark.parametrize("disappears_before_signal", [True, False])
def test_stop_rechecks_ownership_before_signaling(mocked_processes, monkeypatch, disappears_before_signal):
    module, registry, entry, signals = mocked_processes
    observations = iter([True, None] if disappears_before_signal else [True, True, None])
    monkeypatch.setattr(module, "owned", lambda entry: next(observations, None))
    monkeypatch.setattr(module, "members", lambda pgid: [202])
    assert module.stop(registry, grace=0) == [{**entry, "outcome": "unverified"}]
    assert signals == ([] if disappears_before_signal else [(entry["pgid"], signal.SIGTERM)])


def test_stop_does_not_report_gone_when_group_inspection_fails(mocked_processes, monkeypatch):
    module, registry, entry, signals = mocked_processes
    monkeypatch.setattr(module, "inspect", lambda pid: None)
    monkeypatch.setattr(
        module.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 1, "", "error")
    )
    with pytest.raises(module.ProcessError, match="cannot inspect process group"):
        module.stop(registry, grace=0)
    assert signals == []
