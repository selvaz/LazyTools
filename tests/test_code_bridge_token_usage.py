"""Per-job engine usage recording and reporting."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from lazybridge import Store

from lazytools.code_bridge import _jobs, _store, _usage
from lazytools.projects import cost_report
from lazytools.projects.keys import JOB_PREFIX


def test_codex_totals_are_normalized() -> None:
    metadata = SimpleNamespace(
        input_tokens=120,
        cache_read_input_tokens=80,
        output_tokens=30,
        reasoning_tokens=12,
    )
    assert _usage.envelope_usage("codex", metadata) == {
        "input_tokens": 120,
        "cached_input_tokens": 80,
        "output_tokens": 30,
        "reasoning_tokens": 12,
    }


def test_claude_message_usage_is_additive_and_result_has_cost() -> None:
    AssistantMessage = type("AssistantMessage", (), {})
    first = AssistantMessage()
    first.usage = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 4,
        "cache_read_input_tokens": 3,
        "output_tokens": 2,
    }
    second = AssistantMessage()
    second.usage = {
        "input_tokens": 20,
        "cache_creation_input_tokens": 1,
        "cache_read_input_tokens": 8,
        "output_tokens": 5,
    }
    total: dict[str, int] = {}
    for message in (first, second):
        usage, cost = _usage.claude_message_usage(message)
        _usage.add_usage(total, usage)
        assert cost is None
    ResultMessage = type("ResultMessage", (), {})
    result = ResultMessage()
    result.total_cost_usd = 0.42
    assert _usage.claude_message_usage(result) == ({}, 0.42)
    assert total == {
        "input_tokens": 30,
        "cache_creation_input_tokens": 5,
        "cache_read_input_tokens": 11,
        "output_tokens": 7,
    }


def test_recorded_usage_is_exposed_by_status_jobs_and_project_report() -> None:
    store = Store()
    registry = _store.build_job_registry(store)
    job_id = "job-usage"
    registry.write(job_id, "task", tool_name="claude", status="done", result="ok")
    _store.write_meta(store, job_id, {"job_id": job_id, "created_at": 1.0})
    now = datetime.now(UTC)
    store.write(
        f"{JOB_PREFIX}{job_id}",
        {
            "job_id": job_id,
            "plan_id": "project:alpha",
            "status": "done",
            "cost_usd": 0.0,
            "cost_unknown": True,
            "finished_at": now.isoformat(),
        },
    )
    usage = {"input_tokens": 30, "output_tokens": 7}

    _store.record_usage(store, job_id, usage, 0.42)

    assert _jobs.find_job(store, registry, job_id)["usage"] == usage  # type: ignore[index]
    assert _jobs.list_jobs(store, all_jobs=True)[0]["cost_usd"] == 0.42
    project_job = cost_report.project_jobs(store, "alpha")[0]
    assert project_job["usage"] == usage
    assert "cost_unknown" not in project_job
    report = cost_report.project_cost_report(store, "alpha", now=now)
    assert report["usage"] == usage
    assert report["today_usd"] == 0.42
