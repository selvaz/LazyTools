"""Exercise timeout recovery without starting a coding runtime."""

import asyncio
import json
import subprocess
import sys
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from lazybridge import Envelope

import _code_bridge_fakes as fakes
from lazytools.code_bridge import _concurrency, _jobs, _lockfile, _progress, _store, _turn_cleanup, cli
from lazytools.code_bridge._preamble import with_writer_preamble


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("LAZYBRIDGE_SESSIONS_FILE", str(tmp_path / "sessions.json"))
    fakes.install(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.name", "Bridge Test")
    git(repo, "config", "user.email", "bridge@example.invalid")
    git(repo, "commit", "--allow-empty", "-m", "initial")
    return repo


def run(repo, **kwargs):
    return _jobs.run_job(engine_name="codex", cwd=str(repo), root=str(repo.parent),
                         task="Done-when: tests pass", db_path=repo.parent / "jobs.sqlite", **kwargs)


def row(repo, result):
    store = _store.build_store(repo.parent / "jobs.sqlite")
    return _jobs.find_job(store, _store.build_job_registry(store), result.job_id)


@pytest.fixture
def wall_clock(monkeypatch):
    # Git startup latency is unrelated to the timeout behavior under test.
    # Keep asyncio's real timer, but control the bridge's remaining budget.
    now = [0.0]
    clock = SimpleNamespace(time=time.time, monotonic=lambda: now[0], sleep=time.sleep)
    monkeypatch.setattr(_jobs, "time", clock)
    monkeypatch.setattr(_concurrency, "time", clock)
    return now


@pytest.mark.parametrize("raised", [False, "timeout", "durable"])
def test_commit_then_timeout_resumes_same_thread_and_finishes(workspace, monkeypatch, capsys, raised):
    calls = []
    commits = []

    async def turn(engine, prompt, name, **_options):
        engine.finish_turn()
        calls.append((engine, prompt, engine.handle))
        git(workspace, "commit", "--allow-empty", "-m", f"step {len(calls)}")
        commits.append(git(workspace, "rev-parse", "HEAD"))
        if len(calls) == 1:
            if raised == "timeout":
                raise TimeoutError("turn deadline")
            if raised == "durable":
                raise RuntimeError(f"Turn timed out on durable thread {engine.handle}; whether it was committed is unknown")
            return Envelope.error_envelope(RuntimeError(f"Turn timed out on durable thread {engine.handle}; whether it was committed is unknown"))
        return Envelope(payload="finished")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace)
    assert result.status == "done"
    assert calls[0][0] is calls[1][0]
    assert calls[0][2] == calls[1][2]
    assert calls[1][1] == _jobs.CONTINUATION_PROMPT
    record = row(workspace, result)
    assert record["continuations"] == 1
    assert [t["outcome"] for t in record["turns"]] == ["checkpoint", "done"]
    assert [t["commits"] for t in record["turns"]] == [[c] for c in commits]
    assert commits[0] in result.result_path.read_text(encoding="utf-8")
    db = str(workspace.parent / "jobs.sqlite")
    assert cli.main(["status", result.job_id, "--db", db]) == 0
    assert commits[1] in capsys.readouterr().out
    assert cli.main(["result", result.job_id, "--json", "--db", db]) == 0
    assert json.loads(capsys.readouterr().out)["continuations"] == 1


@pytest.mark.parametrize("dirty", [False, True])
def test_timeout_without_changes_fails_no_progress(workspace, monkeypatch, dirty):
    if dirty:
        (workspace / "scratch.txt").write_text("pre-existing scratch", encoding="utf-8")

    async def turn(engine, *args, **_options):
        engine.finish_turn()
        raise TimeoutError("turn deadline")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace)
    assert result.status == "failed"
    assert result.error.startswith("no progress:")
    assert row(workspace, result)["continuations"] == 0


@pytest.mark.parametrize("kind", ["unstaged", "staged", "untracked"])
def test_turn_limit_resumes_for_changed_content_but_stops_when_it_stays_dirty(workspace, monkeypatch, kind):
    path = workspace / "dirty.txt"
    if kind != "untracked":
        path.write_text("original", encoding="utf-8")
        git(workspace, "add", path.name)
        git(workspace, "commit", "-m", "track file")
    path.write_text("dirty before turn", encoding="utf-8")
    if kind == "staged":
        git(workspace, "add", path.name)
    original_status = git(workspace, "status", "--porcelain")
    prompts = []

    async def turn(engine, prompt, *args, **_options):
        engine.finish_turn()
        prompts.append(prompt)
        if len(prompts) == 1:
            path.write_text("modified in turn", encoding="utf-8")
            if kind == "staged":
                git(workspace, "add", path.name)
            assert git(workspace, "status", "--porcelain") == original_status
        raise TimeoutError("turn deadline")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace)
    assert result.status == "failed"
    assert result.error.startswith("no progress:")
    assert prompts[1:] == [_jobs.UNCOMMITTED_CONTINUATION_PROMPT]
    assert [turn["progress"] for turn in row(workspace, result)["turns"]] == [True, False]


@pytest.mark.parametrize(("engine_name", "tracked"), [("claude", False), ("codex", True)])
def test_writer_resumes_with_uncommitted_changes(workspace, monkeypatch, capsys, engine_name, tracked):
    dirty = workspace / "dirty.txt"
    if tracked:
        dirty.write_text("original", encoding="utf-8")
        git(workspace, "add", "dirty.txt")
        git(workspace, "commit", "-m", "track file")
    initial = git(workspace, "rev-parse", "HEAD")
    calls = []

    async def turn(engine, prompt, *args, **_options):
        engine.finish_turn()
        calls.append((prompt, engine.handle))
        if len(calls) == 1:
            dirty.write_text("uncommitted", encoding="utf-8")
            if engine_name == "claude":
                return Envelope.error_envelope(RuntimeError("Reached maximum number of turns (60)"))
            raise TimeoutError("turn deadline")
        assert git(workspace, "rev-parse", "HEAD") == initial
        assert git(workspace, "status", "--porcelain")
        git(workspace, "add", "dirty.txt")
        git(workspace, "commit", "-m", "agent checkpoint")
        return Envelope(payload="finished")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = _jobs.run_job(
        engine_name=engine_name, cwd=str(workspace), root=str(workspace.parent),
        task="Done-when: tests pass", db_path=workspace.parent / "jobs.sqlite", max_continuations=1,
    )

    assert result.status == "done"
    assert calls[1] == (_jobs.UNCOMMITTED_CONTINUATION_PROMPT, calls[0][1])
    assert calls[1][0].startswith("First review `git diff`")
    first = row(workspace, result)["turns"][0]
    assert first["commits"] == [] and first["outcome"] == "checkpoint"
    assert first["continued_with_uncommitted_changes"]
    assert "continued with uncommitted changes" in result.result_path.read_text(encoding="utf-8")
    assert "continued with uncommitted changes" in capsys.readouterr().err


@pytest.mark.parametrize("profile", ["read", "edit-and-run"])
def test_dirty_timeout_respects_writer_profile_and_zero_budget(workspace, monkeypatch, profile):
    async def turn(engine, *args, **_options):
        engine.finish_turn()
        (workspace / "dirty.txt").write_text("uncommitted", encoding="utf-8")
        raise TimeoutError("turn deadline")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace, max_continuations=0, profile=profile, launch_mode="legacy")
    assert result.status == ("failed" if profile == "read" else "partial")
    assert row(workspace, result)["continuations"] == 0
    assert "continued with uncommitted changes" not in result.result_path.read_text(encoding="utf-8")


def test_claude_max_turns_with_commit_resumes_same_session(workspace, monkeypatch):
    calls = []

    async def turn(engine, prompt, name, **_options):
        engine.finish_turn()
        calls.append((prompt, engine.handle))
        if len(calls) == 1:
            git(workspace, "commit", "--allow-empty", "-m", "checkpoint")
            return Envelope.error_envelope(RuntimeError("Reached maximum number of turns (60)"))
        return Envelope(payload="finished")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = _jobs.run_job(
        engine_name="claude", cwd=str(workspace), root=str(workspace.parent), task="Done-when: tests pass",
        db_path=workspace.parent / "jobs.sqlite",
    )

    assert result.status == "done"
    assert calls == [(with_writer_preamble("Done-when: tests pass"), "claude-id-1"), (_jobs.CONTINUATION_PROMPT, "claude-id-1")]
    assert row(workspace, result)["continuations"] == 1


def test_claude_max_turns_without_commit_fails_no_progress(workspace, monkeypatch):
    async def turn(engine, *args, **_options):
        engine.finish_turn()
        return Envelope.error_envelope(RuntimeError("Reached maximum number of turns (60)"))

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = _jobs.run_job(
        engine_name="claude", cwd=str(workspace), root=str(workspace.parent), task="Done-when: tests pass",
        db_path=workspace.parent / "jobs.sqlite",
    )

    assert result.status == "failed"
    assert result.error.startswith("no progress: Reached maximum number of turns (60)")
    assert row(workspace, result)["continuations"] == 0


def test_done_with_uncommitted_file_gets_one_commit_continuation(workspace, monkeypatch):
    calls = []

    async def turn(engine, prompt, name, **_options):
        engine.finish_turn()
        calls.append(prompt)
        (workspace / "dirty.txt").write_text("still uncommitted", encoding="utf-8")
        return Envelope(payload=f"report {len(calls)}")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace, max_continuations=0)

    assert calls == [with_writer_preamble("Done-when: tests pass"), _jobs.COMMIT_CONTINUATION_PROMPT]
    assert result.status == "done"
    assert result.error is None
    warning = "uncommitted: 1 path(s) left after commit recovery"
    assert result.result_path.read_text(encoding="utf-8").startswith(
        f"report 1\n\nreport 2\n\nwarning: {warning}\n\nturn 0"
    )
    record = row(workspace, result)
    assert record["result"] == f"report 1\n\nreport 2\n\nwarning: {warning}"
    assert record["uncommitted"] == "1 path(s) left after commit recovery"
    assert record["continuations"] == 1


def test_governed_edit_job_gets_commit_continuation(workspace, monkeypatch):
    calls = []
    resolve_launch = _jobs._launch.resolve_launch

    def governed_launch(*args, **kwargs):
        args = (*args[:4], "legacy", *args[5:])
        return replace(resolve_launch(*args, **kwargs), mode="governed")

    async def turn(engine, prompt, name, **_options):
        engine.finish_turn()
        calls.append(prompt)
        (workspace / "dirty.txt").write_text("still uncommitted", encoding="utf-8")
        return Envelope(payload=f"report {len(calls)}")

    monkeypatch.setattr(_jobs._launch, "resolve_launch", governed_launch)
    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace, profile="edit", launch_mode="governed", max_continuations=0)

    assert calls == [with_writer_preamble("Done-when: tests pass"), _jobs.COMMIT_CONTINUATION_PROMPT]
    assert result.status == "done"
    assert result.error is None
    warning = "uncommitted: 1 path(s) left after commit recovery"
    assert result.result_path.read_text(encoding="utf-8").startswith(
        f"report 1\n\nreport 2\n\nwarning: {warning}\n\nturn 0"
    )
    record = row(workspace, result)
    assert record["uncommitted"] == "1 path(s) left after commit recovery"
    assert record["continuations"] == 1


def test_failed_commit_continuation_preserves_original_done_report(workspace, monkeypatch):
    calls = []

    async def turn(engine, prompt, name, **_options):
        engine.finish_turn()
        calls.append(prompt)
        (workspace / "dirty.txt").write_text("still uncommitted", encoding="utf-8")
        if len(calls) == 2:
            return Envelope.error_envelope(RuntimeError("commit failed"))
        return Envelope(payload="original report")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace, max_continuations=0)

    warning = "uncommitted: 1 path(s) left after commit recovery"
    assert result.status == "done"
    assert result.error is None
    assert row(workspace, result)["result"] == f"original report\n\nwarning: {warning}"


@pytest.mark.parametrize(
    "options",
    [
        {"profile": "review"},
        {"profile": "edit-and-run", "intentional_review": True, "launch_mode": "legacy"},
    ],
)
def test_read_only_job_preserves_findings_with_dirty_checkout(workspace, monkeypatch, options):
    calls = []

    async def turn(engine, prompt, name, **kwargs):
        engine.finish_turn()
        calls.append(prompt)
        (workspace / "dirty.txt").write_text("existing work", encoding="utf-8")
        return Envelope(payload="review findings")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace, **options)

    assert calls == ["Done-when: tests pass"]
    assert result.status == "done"
    assert row(workspace, result)["result"] == "review findings"
    assert row(workspace, result)["continuations"] == 0


@pytest.mark.parametrize("budget", [0, 2, 10])
def test_progress_each_turn_exhausts_budget_as_partial(workspace, monkeypatch, budget):
    async def turn(engine, *args, **_options):
        engine.finish_turn()
        git(workspace, "commit", "--allow-empty", "-m", "step")
        raise TimeoutError("turn deadline")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace, max_continuations=budget)
    assert result.status == "partial"
    assert "exhausted" in result.error
    assert len(row(workspace, result)["turns"]) == budget + 1
    assert row(workspace, result)["continuations"] == budget
    assert cli.main(["wait", result.job_id, "--db", str(workspace.parent / "jobs.sqlite")]) == 1


def test_push_only_progress_resumes(workspace, monkeypatch):
    git(workspace, "branch", "-m", "feat/progress")
    remote = workspace.parent / "remote.git"
    git(workspace, "init", "--bare", str(remote))
    git(workspace, "remote", "add", "origin", str(remote))
    calls = []

    async def turn(engine, *args, **_options):
        engine.finish_turn()
        calls.append(1)
        if len(calls) == 1:
            git(workspace, "push", "origin", "HEAD:refs/heads/feat/progress")
            raise TimeoutError("turn deadline")
        return Envelope(payload="finished")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace)
    assert result.status == "done"
    checkpoint = row(workspace, result)["turns"][0]
    assert checkpoint["commits"] == []
    assert checkpoint["pushed_refs"][0]["ref"] == "refs/heads/feat/progress"


def test_wall_cap_cancels_turn_after_progress(workspace, monkeypatch, wall_clock):
    async def turn(engine, *args, **_options):
        engine.finish_turn()
        git(workspace, "commit", "--allow-empty", "-m", "step")
        await asyncio.sleep(20)

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace, timeout=10, max_wall=2)
    assert result.status == "partial"
    assert "max wall" in result.error
    assert row(workspace, result)["continuations"] == 0


def test_wall_cap_keeps_earlier_checkpoint_when_latest_turn_has_no_commit(workspace, monkeypatch, wall_clock):
    calls = []

    async def turn(engine, *args, **_options):
        engine.finish_turn()
        calls.append(1)
        if len(calls) == 1:
            git(workspace, "commit", "--allow-empty", "-m", "step")
            wall_clock[0] = 2.0
            raise TimeoutError("turn deadline")
        await asyncio.sleep(20)

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace, timeout=10, max_wall=3)
    assert result.status == "partial"
    assert "max wall" in result.error
    assert row(workspace, result)["continuations"] == 1


def test_wall_cap_during_approval_closes_ticket(workspace, monkeypatch, wall_clock):
    async def turn(engine, *args, **_options):
        engine.finish_turn()
        store = _store.build_store(workspace.parent / "jobs.sqlite")
        job = _jobs.list_jobs(store)[0]
        _store.build_approval_queue(store).create_ticket(task_id=job["job_id"], prompt="waiting")
        await asyncio.sleep(20)

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace, timeout=10, max_wall=2)
    assert result.status == "failed"
    assert result.error.startswith("no progress:")
    tickets = [raw for _, raw in _store.build_store(workspace.parent / "jobs.sqlite").items(prefix=_store.APPROVAL_PREFIX)]
    assert tickets[0]["status"] == "rejected"


def test_wait_crosses_checkpoint(monkeypatch, capsys):
    states = iter([{"status": "checkpoint"}, {"status": "running"}, {"status": "done"}, {"status": "done", "result": "finished"}])
    monkeypatch.setattr(_store, "build_store", lambda *a: None)
    monkeypatch.setattr(_store, "build_job_registry", lambda *a: None)
    monkeypatch.setattr(_jobs, "find_job", lambda *a: next(states))
    monkeypatch.setattr(cli, "_detached_pid", lambda *a: None)
    monkeypatch.setattr(cli.time, "sleep", lambda *a: None)
    assert cli.main(["wait", "job"]) == 0
    assert "finished" in capsys.readouterr().out


@pytest.mark.parametrize("flags", [["--max-continuations", "-1"], ["--max-continuations", "11"], ["--max-wall", "0"], ["--max-wall", "nan"]])
def test_invalid_limits_refused_before_detach(workspace, monkeypatch, flags):
    monkeypatch.setattr(cli, "_spawn_detached", lambda *a: pytest.fail("spawned"))
    assert cli.main(["run", "--detach", "--engine", "codex", "--cwd", str(workspace),
                     "--root", str(workspace.parent), "--task", "x", *flags]) == 2


def test_slot_wait_respects_total_wall_cap(tmp_path, monkeypatch):
    slot = _concurrency.EngineSlot("codex", 1, tmp_path)
    now = [0.0]

    def busy(*args):
        raise _concurrency.EngineBusy("codex", 1, [])

    monkeypatch.setattr(_concurrency.EngineSlot, "try_acquire", busy)
    monkeypatch.setattr(_concurrency.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(_concurrency.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    with pytest.raises(ValueError, match="max-wall"):
        slot.acquire("job", wait=True, deadline=2)
    assert now[0] == 2


def test_detached_child_receives_recovery_options(tmp_path):
    parser = cli.build_parser()
    args = parser.parse_args(["run", "--engine", "codex", "--cwd", str(tmp_path), "--task", "x",
                              "--max-continuations", "2", "--max-wall", "600"])
    child = parser.parse_args(cli._child_argv(args, "job")[3:])
    assert child.max_continuations == 2
    assert child.max_wall == 600


def test_unrelated_remote_commits_do_not_count_as_job_progress(workspace, monkeypatch):
    git(workspace, "branch", "-m", "feat/own")
    remote = workspace.parent / "remote.git"
    git(workspace, "init", "--bare", str(remote))
    git(workspace, "remote", "add", "origin", str(remote))
    git(workspace, "push", "origin", "HEAD:refs/heads/feat/own")

    async def turn(engine, *args, **_options):
        engine.finish_turn()
        tree = git(workspace, "rev-parse", "HEAD^{tree}")
        commit = git(workspace, "commit-tree", tree, "-p", "HEAD", "-m", "unrelated")
        git(workspace, "push", "origin", f"{commit}:refs/heads/feat/other")
        raise TimeoutError("turn deadline")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace)
    assert result.status == "failed"
    assert result.error.startswith("no progress:")
    assert row(workspace, result)["turns"][0]["pushed_refs"] == []
    assert row(workspace, result)["turns"][0]["commits"] == []


def test_git_evidence_probes_run_off_the_event_loop(workspace, monkeypatch):
    main_thread = threading.get_ident()
    observed = []
    for name in ("snapshot", "changes"):
        original = getattr(_progress, name)

        def checked(*args, _original=original, **kwargs):
            observed.append(threading.get_ident())
            assert threading.get_ident() != main_thread
            return _original(*args, **kwargs)

        monkeypatch.setattr(_progress, name, checked)
    assert run(workspace).status == "done"
    assert len(observed) == 3


def test_timed_out_engine_subprocess_is_dead_before_continuation(workspace, monkeypatch):
    processes = []
    calls = []

    async def turn(engine, *args, **_options):
        engine.finish_turn()
        calls.append(1)
        if len(calls) == 1:
            process = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)")
            processes.append(process)
            git(workspace, "commit", "--allow-empty", "-m", "step")
            return Envelope.error_envelope(TimeoutError("turn deadline"))
        assert processes[0].returncode is not None
        assert await processes[0].wait() is not None
        return Envelope(payload="finished")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace)
    assert result.status == "done"
    assert len(calls) == 2
    assert processes[0].returncode is not None


@pytest.mark.parametrize("waits_on_pipes", [False, True])
def test_failed_job_reaps_exited_engine_descendants_and_releases_lock(workspace, monkeypatch, waits_on_pipes):
    events = []
    pipes_closed = asyncio.Event()
    db = workspace.parent / "jobs.sqlite"
    lock = _lockfile.JobLock(_store.locks_dir(db), workspace.resolve())

    class Job:
        def attach_and_resume(self, pid):
            assert pid == 4242
            events.append("attached")

        def close(self):
            events.append("tree stopped")

    def close_pipes():
        events.append("pipes closed")
        pipes_closed.set()

    transport = SimpleNamespace(get_pid=lambda: 4242, get_returncode=lambda: 0, close=close_pipes)
    monkeypatch.setattr(_turn_cleanup, "_WINDOWS", True)
    monkeypatch.setattr(_turn_cleanup, "WindowsProbeJob", Job)
    original = _turn_cleanup.TurnCleanup.__aenter__

    async def spawn(*args, **kwargs):
        assert kwargs["creationflags"] & 4  # attached before any descendant can start
        return transport, object()

    async def enter(cleanup):
        monkeypatch.setattr(asyncio.get_running_loop(), "subprocess_exec", spawn)
        return await original(cleanup)

    async def turn(engine, *args, **kwargs):
        engine.finish_turn()
        await asyncio.get_running_loop().subprocess_exec()
        if waits_on_pipes:
            try:
                await asyncio.sleep(60)
            finally:
                await pipes_closed.wait()
        return Envelope.error_envelope(RuntimeError("engine failed"))

    monkeypatch.setattr(_turn_cleanup.TurnCleanup, "__aenter__", enter)
    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace, timeout=0.25)
    assert result.status == "failed"
    assert events == ["attached", "tree stopped", "pipes closed"]
    assert not lock.path.exists()


def test_late_cancellation_ticket_is_closed_before_continuation(workspace, monkeypatch):
    store = _store.build_store(workspace.parent / "jobs.sqlite")
    queue = _store.build_approval_queue(store)
    sweeps = []
    closed = _jobs.close_pending_tickets
    calls = []
    late = []

    def close(*args):
        sweeps.append(1)
        closed(*args)

    async def turn(engine, *args, **_options):
        engine.finish_turn()
        calls.append(1)
        if len(calls) == 1:
            job_id = _jobs.list_jobs(store)[0]["job_id"]
            ready = asyncio.Event()

            async def late_callback():
                ready.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    assert len(sweeps) == 1
                    late.append(queue.create_ticket(task_id=job_id, prompt="late callback ticket"))

            callback = asyncio.create_task(late_callback())
            await ready.wait()
            assert not callback.done()
            git(workspace, "commit", "--allow-empty", "-m", "step")
            raise TimeoutError("turn deadline")
        assert len(sweeps) >= 2
        assert queue.get_ticket(late[0].approval_id).status == "rejected"
        return Envelope(payload="finished")

    monkeypatch.setattr(_jobs, "close_pending_tickets", close)
    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace)
    assert result.status == "done"
    assert len(late) == 1
    assert _jobs.pending_ticket_ids(store, result.job_id) == []


def test_terminal_cleanup_does_not_wait_twice_for_a_stuck_callback(workspace, monkeypatch):
    original = _jobs.TurnCleanup

    class ShortCleanup(original):
        def __init__(self):
            super().__init__(timeout=0.1)

    async def turn(engine, *args, **kwargs):
        engine.finish_turn()
        started = asyncio.Event()

        async def stuck_callback():
            started.set()
            while True:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass

        callback = asyncio.create_task(stuck_callback())
        await started.wait()
        assert not callback.done()
        return Envelope.error_envelope(RuntimeError("engine failed"))

    def unbounded_close(_runner):
        pytest.fail("runner waited for the callbacks after bounded cleanup")

    monkeypatch.setattr(_jobs, "TurnCleanup", ShortCleanup)
    monkeypatch.setattr(_jobs, "_run_agent", turn)
    monkeypatch.setattr(asyncio.Runner, "close", unbounded_close)
    result = run(workspace)
    assert result.status == "failed"
    assert "1 callback task(s)" in result.error
    assert not _lockfile.JobLock(_store.locks_dir(workspace.parent / "jobs.sqlite"), workspace.resolve()).path.exists()


def test_cleanup_failure_prevents_automatic_continuation(workspace, monkeypatch):
    original = _jobs.TurnCleanup
    calls = []

    class IncompleteCleanup(original):
        async def __aexit__(self, *args):
            await super().__aexit__(*args)
            self.error = "subprocess termination could not be verified"

    async def turn(engine, *args, **_options):
        engine.finish_turn()
        calls.append(1)
        git(workspace, "commit", "--allow-empty", "-m", "step")
        raise TimeoutError("turn deadline")

    monkeypatch.setattr(_jobs, "TurnCleanup", IncompleteCleanup)
    monkeypatch.setattr(_jobs, "_run_agent", turn)
    result = run(workspace)
    assert result.status == "partial"
    assert "termination could not be verified" in result.error
    assert len(calls) == 1


def test_wait_reports_dead_checkpoint_owner_without_pid_file(monkeypatch, capsys):
    job = {"job_id": "job", "status": "checkpoint", "pid": 999999}
    monkeypatch.setattr(_store, "build_store", lambda *a: None)
    monkeypatch.setattr(_store, "build_job_registry", lambda *a: None)
    monkeypatch.setattr(_jobs, "find_job", lambda *a: job)
    monkeypatch.setattr(cli, "_detached_pid", lambda *a: None)
    monkeypatch.setattr(_lockfile, "_pid_alive", lambda pid: False)
    assert cli.main(["wait", "job", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "died"
    assert result["last_status"] == "checkpoint"
