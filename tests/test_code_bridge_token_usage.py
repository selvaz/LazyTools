"""Per-job engine usage recording and reporting."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from lazybridge import Envelope, Store
from lazybridge.engines.codex.app_server import CodexAppServerClient

import _code_bridge_fakes as fakes
from lazytools.code_bridge import _jobs, _store, _usage
from lazytools.code_bridge.cli import main
from lazytools.connectors.projects import ProjectsTools
from lazytools.projects import cost_report
from lazytools.projects.keys import JOB_PREFIX
from lazytools.projects.plan_edit import _board_key
from lazytools.projects.task_service import PlacementEvidence, ProjectTaskService, TaskPrincipal


def test_codex_reasoning_is_recovered_from_real_rollout_shape(tmp_path) -> None:
    thread_id = "019abc-thread"
    rollout = tmp_path / "sessions" / "2026" / f"rollout-{thread_id}.jsonl"
    rollout.parent.mkdir(parents=True)
    records = [
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"reasoning_output_tokens": 7}}}},
        {"type": "turn_context", "payload": {"turn_id": "second"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"reasoning_output_tokens": 19}}}},
        {"type": "event_msg", "payload": {"type": "task_complete", "message": "done"}},
    ]
    rollout.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")

    assert _usage.codex_reasoning_tokens(tmp_path, thread_id) == 12
    assert _usage.codex_reasoning_tokens(tmp_path, thread_id, after_turn=0) == 12


def test_legacy_codex_resume_counts_only_the_new_turn(tmp_path) -> None:
    thread_id = "019abc-legacy-resume"
    rollout = tmp_path / "sessions" / f"rollout-{thread_id}.jsonl"
    rollout.parent.mkdir()
    records = [
        {"type": "turn_context", "payload": {"turn_id": "earlier"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"reasoning_output_tokens": 9}}}},
    ]
    rollout.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")
    after_turn = _usage.codex_turn_count(tmp_path, thread_id)

    records.extend([
        {"type": "turn_context", "payload": {"turn_id": "current"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"reasoning_output_tokens": 15}}}},
    ])
    rollout.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")

    assert after_turn == 1
    assert _usage.codex_reasoning_tokens(
        tmp_path, thread_id, after_turn=after_turn,
    ) == 6


def test_codex_reasoning_uses_turn_start_when_compaction_adds_turn_context(tmp_path) -> None:
    thread_id = "019abc-compacted"
    rollout = tmp_path / "sessions" / "2026" / f"rollout-{thread_id}.jsonl"
    rollout.parent.mkdir(parents=True)
    records = [
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"reasoning_output_tokens": 11}}}},
        {"type": "event_msg", "payload": {"type": "task_started"}},
        {"type": "turn_context", "payload": {"turn_id": "current"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"reasoning_output_tokens": 17}}}},
        # Codex writes another context after compacting the active turn. Tokens
        # spent before it still belong to this turn and must not become baseline.
        {"type": "turn_context", "payload": {"turn_id": "current", "compacted": True}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"reasoning_output_tokens": 29}}}},
        {"type": "event_msg", "payload": {"type": "task_complete", "message": "done"}},
    ]
    rollout.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")

    assert _usage.codex_reasoning_tokens(tmp_path, thread_id) == 18


def test_codex_reasoning_finds_governed_child_home(tmp_path) -> None:
    thread_id = "019abc-governed"
    rollout = tmp_path / "codex-random" / "sessions" / "2026" / f"rollout-{thread_id}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"reasoning_output_tokens": 9},
    }}}), encoding="utf-8")

    assert _usage.codex_reasoning_tokens(tmp_path, thread_id) == 9


def test_codex_reasoning_ignores_rollout_removed_during_discovery(tmp_path, monkeypatch) -> None:
    thread_id = "019abc-removed"
    rollout = tmp_path / "sessions" / f"rollout-{thread_id}.jsonl"
    rollout.parent.mkdir()
    rollout.write_text("{}", encoding="utf-8")
    original_stat = type(rollout).stat

    def raced_stat(path, *args, **kwargs):
        if path == rollout:
            raise FileNotFoundError(path)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(type(rollout), "stat", raced_stat)

    assert _usage.codex_reasoning_tokens(tmp_path, thread_id) == 0


def test_resumed_codex_only_records_turns_started_by_this_invocation(
    tmp_path, monkeypatch
) -> None:
    fakes.install(monkeypatch)
    db_path = tmp_path / "bridge.sqlite"
    repo = tmp_path / "repo"
    repo.mkdir()
    thread_id = "durable-thread"
    rollout = tmp_path / "sessions" / f"rollout-{thread_id}.jsonl"
    rollout.parent.mkdir()
    records = [
        {"type": "event_msg", "payload": {"type": "task_started"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"reasoning_output_tokens": 11}}}},
    ]
    rollout.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    async def run_transport(_client, *, progress, **_kwargs):
        progress["thread_id"] = thread_id
        call = getattr(run_transport, "call", 0)
        run_transport.call = call + 1
        if call == 0:
            raise RuntimeError("startup failed before starting a turn")
        records.extend([
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"reasoning_output_tokens": 18 if call == 1 else 23}}}},
        ])
        rollout.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")
        if call == 1:
            raise RuntimeError("new turn failed after reporting usage")
        return SimpleNamespace(thread_id=thread_id)

    async def run_agent(agent, prompt):
        client = agent.engine.kwargs["client"]
        with pytest.raises(RuntimeError, match="startup failed"):
            await client.run(progress={}, thread_id=thread_id)
        with pytest.raises(RuntimeError, match="new turn failed"):
            await client.run(progress={}, thread_id=thread_id)
        await client.run(progress={}, thread_id=thread_id)
        return Envelope(task=prompt, payload="done")

    monkeypatch.setattr(CodexAppServerClient, "run", run_transport)
    monkeypatch.setattr(fakes.FakeAgent, "run", run_agent)

    result = _jobs.run_job(
        engine_name="codex", cwd=str(repo), root=str(tmp_path), task="do it",
        db_path=db_path, launch_mode="legacy",
    )

    with _store.build_store(db_path) as store:
        row = _jobs.find_job(store, _store.build_job_registry(store), result.job_id)
    assert result.status == "done", result.error
    # The existing 11-token turn is not charged after the startup failure;
    # only the new failed (7) and successful (5) turns belong to this job.
    assert row["usage"]["reasoning_tokens"] == 12


def test_claude_usage_deduplicates_revisions_and_uses_final_output() -> None:
    AssistantMessage = type("AssistantMessage", (), {})
    first = AssistantMessage()
    first.message_id = "response-1"
    first.usage = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 4,
        "cache_read_input_tokens": 3,
        "output_tokens": 2,
    }
    revision = AssistantMessage()
    revision.message_id = "response-1"
    revision.usage = {**first.usage, "output_tokens": 5}
    second = AssistantMessage()
    second.message_id = "response-2"
    second.usage = {
        "input_tokens": 20,
        "cache_creation_input_tokens": 1,
        "cache_read_input_tokens": 8,
        "output_tokens": 4,
    }
    ResultMessage = type("ResultMessage", (), {})
    result = ResultMessage()
    result.usage = {"output_tokens": 12}
    result.total_cost_usd = 0.42

    aggregate = _usage.ClaudeUsage()
    for message in (first, revision, second, result):
        aggregate.record(message)

    assert aggregate.tokens == {
        "input_tokens": 30,
        "cache_creation_input_tokens": 5,
        "cache_read_input_tokens": 11,
        "output_tokens": 12,
    }
    assert aggregate.total_cost_usd == 0.42


def test_claude_usage_adds_final_output_across_continuation_queries() -> None:
    AssistantMessage = type("AssistantMessage", (), {})
    ResultMessage = type("ResultMessage", (), {})
    aggregate = _usage.ClaudeUsage()
    for response_id, streamed_output, final_output in (("first", 2, 5), ("continuation", 3, 7)):
        assistant = AssistantMessage()
        assistant.message_id = response_id
        assistant.usage = {"input_tokens": 10, "output_tokens": streamed_output}
        result = ResultMessage()
        result.usage = {"output_tokens": final_output}
        aggregate.record(assistant)
        aggregate.record(result)

    assert aggregate.tokens == {"input_tokens": 20, "cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 0, "output_tokens": 12}


def test_recorded_usage_creates_claimed_row_in_separate_project_store() -> None:
    bridge_store = Store()
    project_store = Store()
    registry = _store.build_job_registry(bridge_store)
    job_id = "job-usage"
    registry.write(job_id, "task", tool_name="claude", status="done", result="ok")
    _store.write_meta(bridge_store, job_id, {"job_id": job_id, "created_at": 1.0})
    usage = {"input_tokens": 30, "output_tokens": 7}

    _store.record_usage(
        bridge_store, job_id, usage, 0.42, project_store=project_store,
        project_id="alpha", task_id="task-1", status="done",
    )

    assert _jobs.find_job(bridge_store, registry, job_id)["usage"] == usage  # type: ignore[index]
    project_job = cost_report.project_jobs(project_store, "alpha")[0]
    assert project_job["task_id"] == "task-1"
    assert project_job["usage"] == usage
    assert "cost_unknown" not in project_job
    report = cost_report.project_cost_report(project_store, "alpha", now=datetime.now(UTC))
    assert report["usage"] == usage
    assert report["today_usd"] == 0.42


@pytest.mark.parametrize("result_write_fails", [False, True])
def test_claimed_local_job_usage_is_visible_in_cli_and_project_report(
    tmp_path, monkeypatch, capsys, result_write_fails
) -> None:
    project_id = "usage-integration"
    project_db = tmp_path / "projects.sqlite"
    bridge_db = tmp_path / "bridge.sqlite"
    repo = tmp_path / "repo"
    repo.mkdir()
    tools = ProjectsTools(store_db=str(project_db), allow_write=True)
    tools.projects_create(project_id, "Usage", "Verify accounting")
    plan = [
        {"task_id": "write", "text": "Do the work", "tier": "basic", "requested_profile": "read",
         "acceptance_criteria": ["The output contains usage data"]},
        {"task_id": "verify", "text": "Verify the work", "tier": "basic",
         "dependency_ids": ["write"],
         "acceptance_criteria": ["The usage total equals the engine sample"]},
    ]
    args = (project_id, "Usage is visible", "2027-01-01T00:00:00Z", plan)
    assert tools.projects_review_plan(*args)["ok"]
    tools.projects_promote(*args)

    service = ProjectTaskService(str(project_db), lease_seconds=60)
    task_id = f"{project_id}/write"
    with Store(db=str(project_db)) as project_store:
        revision = project_store.read(_board_key(project_id))["tasks"][0]["revision"]
    service.record_placement(task_id, revision, PlacementEvidence(
        placement="local", eligible=True, reason="test", reference="placement-1",
        expires_at=service.clock() + 60, engine_family="codex",
    ))
    worker = TaskPrincipal(actor="worker", role="worker", projects=(project_id,))
    claim = service.claim(worker, task_id, revision, "claim-1")["claim"]
    monkeypatch.setenv("LAZYTOOLS_PROJECTS_STORE_DB", str(project_db))
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_TASK_PRINCIPAL", worker.model_dump_json())
    monkeypatch.setenv("LAZYBRIDGE_SESSIONS_FILE", str(tmp_path / "sessions.json"))
    script = fakes.install(monkeypatch)
    script.usage = {"input_tokens": 30, "cache_read_input_tokens": 8,
                    "output_tokens": 7, "reasoning_tokens": 3}
    if result_write_fails:
        def fail_result_write(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(_jobs, "_write_result", fail_result_write)

    result = _jobs.run_job(
        engine_name="codex", cwd=str(repo), root=str(tmp_path), task="do it",
        db_path=bridge_db, task_id=task_id, claim_token=claim["claim_token"], launch_mode="legacy",
    )
    assert result.status == ("failed" if result_write_fails else "done")
    capsys.readouterr()

    assert main(["status", result.job_id, "--json", "--db", str(bridge_db)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["usage"] == {"input_tokens": 30, "cached_input_tokens": 8,
                               "output_tokens": 7, "reasoning_tokens": 0}
    assert main(["jobs", "--all", "--json", "--db", str(bridge_db)]) == 0
    jobs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert next(row for row in jobs if row["job_id"] == result.job_id)["usage"] == status["usage"]

    report = tools.projects_cost_report(project_id)
    assert report["usage_scope"] == "lifetime"
    assert report["usage_by_engine"] == {"codex": status["usage"]}
    assert report["jobs_by_status"] == {result.status: 1}


def test_project_usage_refuses_an_unrelated_existing_job_id() -> None:
    bridge_store = Store()
    project_store = Store()
    project_store.write(
        f"{JOB_PREFIX}shared-id",
        {"job_id": "shared-id", "plan_id": "project:other", "task_id": "other-task"},
    )

    with pytest.raises(ValueError, match="owned by another task"):
        _store.record_usage(
            bridge_store, "shared-id", {"input_tokens": 1}, project_store=project_store,
            project_id="alpha", task_id="task-1",
        )

    assert project_store.read(f"{JOB_PREFIX}shared-id")["plan_id"] == "project:other"


def test_resumed_claude_session_records_only_incremental_cost() -> None:
    store = Store()

    assert _store.settle_session_cost(store, "claude", "session-1", 0.40) == 0.40
    assert _store.settle_session_cost(store, "claude", "session-1", 0.50) == pytest.approx(0.10)


def test_first_observation_of_preexisting_claude_session_keeps_job_cost_unknown() -> None:
    store, project_store = Store(), Store()

    first_cost = _store.settle_session_cost(
        store, "claude", "session-old", 2.50, prior_session_id="session-old"
    )
    _store.record_usage(
        store, "first-job", {"input_tokens": 1}, first_cost, project_store=project_store,
        project_id="alpha", task_id="first-task", status="done",
    )

    assert first_cost is None
    assert cost_report.project_jobs(project_store, "alpha")[0]["cost_unknown"] is True
    assert _store.settle_session_cost(store, "claude", "session-old", 2.75) == pytest.approx(0.25)


def test_resumed_claude_session_can_return_a_new_session_id() -> None:
    store = Store()
    assert _store.settle_session_cost(store, "claude", "session-old", 0.40) == 0.40

    assert _store.settle_session_cost(
        store, "claude", "session-new", 0.50, prior_session_id="session-old"
    ) == pytest.approx(0.10)
