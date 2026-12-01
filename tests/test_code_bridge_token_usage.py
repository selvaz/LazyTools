"""Per-job engine usage recording and reporting."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from lazybridge import Store

from lazytools.code_bridge import _jobs, _store, _usage
from lazytools.projects import cost_report
from lazytools.projects.keys import JOB_PREFIX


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
