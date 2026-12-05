"""Bound the waker without sleeping or launching a real runner."""

import json
from subprocess import CompletedProcess, TimeoutExpired

import pytest

from lazytools.pipeline import run, waker


class Clock:
    def __init__(self):
        self.elapsed = 0
        self.sleeps = []

    def monotonic(self):
        return self.elapsed

    def time(self):
        return 1000 + self.elapsed

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.elapsed += seconds


@pytest.mark.parametrize(("options", "limit", "timeouts", "sleeps"), [
    (["--max-wakes", "2"], "--max-wakes", [28800, 28795], [5]),
    (["--max-wall", "2.5", "--max-wakes", "2"], "--max-wall", [2.5], [2.5]),
])
def test_waker_stops_at_first_limit(monkeypatch, capsys, options, limit, timeouts, sleeps):
    clock = Clock()
    monkeypatch.setattr(waker, "time", clock)
    seen = []

    def execute(command, *, timeout, **_):
        seen.append(timeout)
        event = json.dumps({"status": "waiting", "wake_at": clock.time() + 5})
        return CompletedProcess(command, run.WAITING, event, "")

    monkeypatch.setattr(waker.subprocess, "run", execute)
    assert waker.main([*options, "--interval", "1", "land", "17"]) == waker.LIMIT_REACHED
    assert seen == timeouts
    assert clock.sleeps == sleeps
    assert capsys.readouterr().err.splitlines() == [
        f"Waker reached {limit}. Resume the same command to continue from its checkpoint."
    ]


def test_waker_applies_wall_limit_to_the_runner_process(monkeypatch, capsys):
    clock = Clock()
    monkeypatch.setattr(waker, "time", clock)

    def execute(command, *, timeout, **_):
        assert timeout == 2
        clock.elapsed += timeout
        raise TimeoutExpired(command, timeout)

    monkeypatch.setattr(waker.subprocess, "run", execute)
    assert waker.main(["--max-wall", "2", "land", "17"]) == waker.LIMIT_REACHED
    assert "--max-wall" in capsys.readouterr().err
    assert clock.sleeps == []


@pytest.mark.parametrize(("status", "exit_code"), [
    ("needs-decision", run.NEEDS_DECISION),
    ("needs decision", run.WAITING),
    ("unknown", run.WAITING),
])
def test_waker_stops_when_a_decision_is_needed(monkeypatch, capsys, status, exit_code):
    clock = Clock()
    monkeypatch.setattr(waker, "time", clock)
    calls = []
    event = {"status": status, "reason": "A lead decision is required"}

    def execute(command, **_):
        calls.append(command)
        return CompletedProcess(command, exit_code, json.dumps(event), "")

    monkeypatch.setattr(waker.subprocess, "run", execute)
    assert waker.main(["land", "17"]) == run.NEEDS_DECISION
    assert len(calls) == 1
    assert clock.sleeps == []
    assert json.loads(capsys.readouterr().out) == event


@pytest.mark.parametrize(("main", "args"), [
    (run.main, ["land", "bad-pr"]),
    (run.main, ["land", "17", "--writer-deadline", "nan"]),
    (waker.main, ["--max-wakes", "0", "land", "17"]),
    (waker.main, ["--max-wall", "inf", "land", "17"]),
])
def test_argument_errors_have_a_usage_exit_code(main, args, capsys):
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == run.USAGE
    assert "error:" in capsys.readouterr().err
