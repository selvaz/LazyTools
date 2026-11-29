"""lazytools.connectors.projects.ProjectsTools -- the MCP-facing wrapper.

test_mcp_surface_contract.py pins the exact tool-name sets; this file
exercises BEHAVIOR: the owner-default view, the brake switch reaching
through to the read-only brake_status tool, write-tool invariants, and the
one safe-by-default property that matters most for this provider --
constructing it with no configuration at all must never touch a real file.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from lazybridge import Store

from lazytools.connectors.projects import ProjectsTools
from lazytools.projects import brake, owner


def _rw(tmp_path) -> ProjectsTools:
    return ProjectsTools(store_db=str(tmp_path / "store.sqlite"), allow_write=True)


def test_constructing_with_no_config_is_in_memory(monkeypatch) -> None:
    monkeypatch.delenv("LAZYTOOLS_PROJECTS_STORE_DB", raising=False)
    monkeypatch.delenv("LAZYCEO_CEO_STORE_DB", raising=False)
    tools = ProjectsTools()
    assert isinstance(tools._store, Store)
    assert tools._store._db is None


def test_env_var_resolution_order(tmp_path, monkeypatch) -> None:
    explicit = str(tmp_path / "explicit.sqlite")
    env_path = str(tmp_path / "env.sqlite")
    ceo_env_path = str(tmp_path / "ceo-env.sqlite")
    monkeypatch.setenv("LAZYTOOLS_PROJECTS_STORE_DB", env_path)
    monkeypatch.setenv("LAZYCEO_CEO_STORE_DB", ceo_env_path)

    # explicit wins over both env vars
    assert ProjectsTools(store_db=explicit)._store._db == explicit
    # LAZYTOOLS_PROJECTS_STORE_DB wins over LAZYCEO_CEO_STORE_DB
    assert ProjectsTools()._store._db == env_path

    monkeypatch.delenv("LAZYTOOLS_PROJECTS_STORE_DB", raising=False)
    assert ProjectsTools()._store._db == ceo_env_path


def test_read_only_default_omits_write_tools(tmp_path) -> None:
    ro = ProjectsTools(store_db=str(tmp_path / "s.sqlite"), allow_write=False)
    names = {t.name for t in ro.as_tools()}
    assert "projects_create" not in names
    assert "projects_accept_verification" not in names
    assert "projects_list" in names


def test_projects_create_defaults_owner_to_claude(tmp_path) -> None:
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "an objective")
    record = pt.projects_get("alpha")
    assert record is not None
    assert record["owner"] == "claude"
    assert record["brake_enabled"] is True


def test_projects_list_default_view_excludes_ceo(tmp_path) -> None:
    pt = _rw(tmp_path)
    pt.projects_create("mine", "Mine", "x")
    owner.set_project_owner(pt._store, "legacy-ceo", "ceo")
    from lazytools.projects import records

    records.open_project(pt._store, project_id="legacy-ceo", title="Legacy", objective="y")

    default_view = {p["project_id"] for p in pt.projects_list()}
    assert default_view == {"mine"}
    all_view = {p["project_id"] for p in pt.projects_list(owner="all")}
    assert all_view == {"mine", "legacy-ceo"}
    ceo_view = {p["project_id"] for p in pt.projects_list(owner="ceo")}
    assert ceo_view == {"legacy-ceo"}


def test_projects_set_brake_enabled_reaches_brake_status(tmp_path) -> None:
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    assert brake.get_project_brake_enabled(pt._store, "alpha") is True

    msg = pt.projects_set_brake_enabled("alpha", False)
    assert "OFF" in msg
    status = pt.projects_brake_status("alpha", "codex")
    assert status["brake_enabled"] is False
    assert status["would_admit"] is True


def test_projects_brake_status_disabled_never_touches_telemetry(tmp_path, monkeypatch) -> None:
    """A disabled brake must answer without calling read_quota_sync at all --
    not just ignore its result. Found by Codex review."""
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    pt.projects_set_brake_enabled("alpha", False)

    from lazytools.connectors.projects import tools as tools_module

    def _boom(engine):
        raise AssertionError("read_quota_sync must not be called when the brake is disabled")

    monkeypatch.setattr(tools_module._quota, "read_quota_sync", _boom)
    status = pt.projects_brake_status("alpha", "codex")
    assert status["would_admit"] is True


def test_projects_brake_status_agrees_with_shadow_mode(tmp_path, monkeypatch) -> None:
    """Under LAZYTOOLS_PROJECTS_ADMISSION_SHADOW=1 a real admit() never actually
    refuses -- brake_status must report the same would_admit=True, not a raw
    decide() verdict that ignores shadow mode. Found by Codex review."""
    from lazytools.projects import admission as admission_module

    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    monkeypatch.setenv(admission_module.SHADOW_ENV, "1")

    over_ceiling = admission_module.TelemetryReading(
        engine="codex",
        source="test",
        observed_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
        windows=(
            admission_module.WindowReading(window_id="w", used_percent=99.0, duration_minutes=300, resets_at=None),
        ),
    )
    monkeypatch.setattr("lazytools.connectors.projects.tools._quota.read_quota_sync", lambda engine: over_ceiling)
    status = pt.projects_brake_status("alpha", "codex")
    assert status["would_admit"] is True
    assert status["shadow"] is True


@pytest.mark.parametrize("left,right,expected", [
    ("src/**/*.py", "src/file.py", True),
    ("src/**/a?.py", "src/x/a[0-9].py", True),
    ("src/[a-c]*.py", "src/[d-f]*.py", False),
    ("src/*.py", "src/nested/file.py", False),
    ("src/a*.py", "src/b*.py", False),
])
def test_touch_glob_intersection(left: str, right: str, expected: bool) -> None:
    from lazytools.projects.task_fields import touches_overlap

    assert touches_overlap({"repo": "r", "touches": [left]}, {"repo": "r", "touches": [right]}) is expected


def test_review_warns_about_unordered_overlapping_touches(tmp_path) -> None:
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    tasks = [
        {"task_id": "A", "text": "a", "acceptance_criteria": ["a passes"],
         "repo": "r", "touches": ["src/**/*.py"]},
        {"task_id": "B", "text": "b", "acceptance_criteria": ["b passes"],
         "repo": "r", "touches": ["src/a*.py"]},
        {"task_id": "C", "text": "c", "acceptance_criteria": ["c passes"],
         "repo": "r", "touches": ["src/abc.py"], "dependency_ids": ["B"]},
        {"task_id": "D", "text": "d", "acceptance_criteria": ["d passes"],
         "repo": "other", "touches": ["src/abc.py"]},
    ]
    result = pt.projects_review_plan("alpha", "obs", "2026-12-01T00:00:00+00:00", tasks)
    assert result["ok"]
    assert result["warnings"] == ["touches overlap between A and B without a dependency path",
                                  "touches overlap between A and C without a dependency path"]
    assert "promoted" in pt.projects_promote("alpha", "obs", "2026-12-01T00:00:00+00:00", tasks)
    assert pt._store.read("blackboard:project:alpha")["tasks"][0]["touches"] == ["src/**/*.py"]


def test_review_and_promote_plan_with_repository_labels(tmp_path) -> None:
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    tasks = [
        {"text": "a", "acceptance_criteria": ["a passes"], "repo": "local-repo"},
        {"text": "b", "acceptance_criteria": ["b passes"], "repo": "another-repo"},
    ]
    args = ("alpha", "obs", "2026-12-01T00:00:00+00:00", tasks)

    assert pt.projects_review_plan(*args)["ok"]
    assert pt.projects_promote(*args).startswith("promoted")
    assert [task["repo"] for task in pt._store.read("blackboard:project:alpha")["tasks"]] == [
        "local-repo", "another-repo"
    ]


def test_projects_pause_resume_close_lifecycle(tmp_path) -> None:
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    review = pt.projects_review_plan(
        "alpha",
        "obs",
        "2026-12-01T00:00:00+00:00",
        [{"text": "t0", "acceptance_criteria": ["c0 passes"]}, {"text": "t1", "acceptance_criteria": ["c1 passes"]}],
    )
    assert review["ok"] is True
    pt.projects_promote(
        "alpha",
        "obs",
        "2026-12-01T00:00:00+00:00",
        [{"text": "t0", "acceptance_criteria": ["c0 passes"]}, {"text": "t1", "acceptance_criteria": ["c1 passes"]}],
    )

    assert "paused project" in pt.projects_pause("alpha")
    assert "resumed project" in pt.projects_resume("alpha")

    closed_while_open_tasks = pt.projects_close("alpha")
    assert closed_while_open_tasks.startswith("REJECTED") and "unfinished task" in closed_while_open_tasks

    pt.projects_retire_task("alpha", 0, "t0", "not needed", "obsolete")
    pt.projects_retire_task("alpha", 1, "t1", "not needed", "obsolete")
    assert "closed project" in pt.projects_close("alpha")


def test_projects_set_owner_and_set_deadline(tmp_path) -> None:
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    assert "now owned by 'shared'" in pt.projects_set_owner("alpha", "shared")
    shared = pt.projects_get("alpha")
    assert shared is not None and shared["owner"] == "shared"

    bad = pt.projects_set_deadline("alpha", "not-a-date")
    assert bad.startswith("REJECTED")

    # set_project_deadline's own mechanism only allows open/paused/done, not draft
    msg = pt.projects_set_deadline("alpha", "2026-12-31T00:00:00+00:00")
    assert msg.startswith("REJECTED")


def test_projects_add_note_and_read_back(tmp_path) -> None:
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    pt.projects_add_note("alpha", "checked in with the operator", origin="claude")
    notes = pt.projects_notes("alpha")
    assert len(notes) == 1
    assert notes[0]["note"] == "checked in with the operator"
    assert notes[0]["origin"] == "claude"


def test_projects_quota_tool_never_raises_on_unreachable_provider(tmp_path) -> None:
    """No Codex/Claude Code CLI is necessarily available in this test
    environment -- the tool must report an error field, never throw."""
    pt = _rw(tmp_path)
    result = pt.projects_quota("codex")
    assert result["engine"] == "codex"
    assert "windows" in result


def test_projects_cost_report_and_jobs_empty_for_new_project(tmp_path) -> None:
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    report = pt.projects_cost_report("alpha")
    assert report["job_count"] == 0
    assert pt.projects_jobs("alpha") == []


def _promoted(tmp_path) -> ProjectsTools:
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    subtasks = [
        {"text": "t0", "acceptance_criteria": ["c0 passes"]},
        {"text": "t1", "acceptance_criteria": ["c1 passes"]},
    ]
    assert pt.projects_review_plan("alpha", "obs", "2026-12-01T00:00:00+00:00", subtasks)["ok"] is True
    pt.projects_promote("alpha", "obs", "2026-12-01T00:00:00+00:00", subtasks)
    return pt


def test_projects_get_task_returns_stored_revision_and_checks(tmp_path) -> None:
    pt = _rw(tmp_path)
    pt.projects_create("alpha", "Alpha", "x")
    tasks = [
        {"task_id": "build", "text": "build it", "checks": ["pytest"],
         "acceptance_criteria": ["tests pass"]},
        {"task_id": "review", "text": "review it", "acceptance_criteria": ["review passes"]},
    ]
    assert pt.projects_review_plan("alpha", "obs", "2026-12-01T00:00:00+00:00", tasks)["ok"]
    pt.projects_promote("alpha", "obs", "2026-12-01T00:00:00+00:00", tasks)

    stored = pt.projects_get_task("alpha", "build")
    assert stored["revision"] == pt._store.read("blackboard:project:alpha")["tasks"][0]["revision"]
    assert stored["checks"] == ["pytest"]


def test_projects_get_task_errors_on_unknown_ids_and_is_read_only(tmp_path) -> None:
    pt = ProjectsTools(store_db=str(tmp_path / "store.sqlite"), allow_write=False)
    with pytest.raises(ValueError, match="unknown project"):
        pt.projects_get_task("missing", "task")
    writer = _promoted(tmp_path)
    with pytest.raises(ValueError, match="unknown task"):
        writer.projects_get_task("alpha", "missing")
    assert "projects_get_task" in {tool.name for tool in pt.as_tools()}


@pytest.mark.parametrize("value", ["2026-11-13T18:00", "2026-11-13"])
def test_mcp_deadlines_require_offset_without_mutating_state(tmp_path, value):
    pt = _promoted(tmp_path)
    before = pt.projects_get("alpha")
    message = pt.projects_set_deadline("alpha", value)
    assert message == "REJECTED: target_completion_at needs an explicit UTC offset, e.g. 2026-11-13T18:00-08:00"
    assert pt.projects_get("alpha") == before

    pt.projects_create("draft", "Draft", "objective")
    draft = pt.projects_get("draft")
    result = pt.projects_review_plan(
        "draft",
        "obs",
        value,
        [
            {"text": "t0", "acceptance_criteria": ["c0 passes"]},
            {"text": "t1", "acceptance_criteria": ["c1 passes"]},
        ],
    )
    assert result == {
        "ok": False,
        "findings": ["REJECTED: deadline needs an explicit UTC offset, e.g. 2026-11-13T18:00-08:00"],
        "digest": None,
    }
    assert pt.projects_get("draft") == draft


@pytest.mark.parametrize("field", ["planned_start_at", "due_at"])
@pytest.mark.parametrize("value", ["2026-11-13T18:00", "2026-11-13"])
def test_mcp_schedule_requires_offset_without_mutating_board(tmp_path, field, value):
    pt = _promoted(tmp_path)
    before = pt._store.read("blackboard:project:alpha")
    arguments = {"planned_start_at": "2026-11-13T10:00-08:00", "due_at": "2026-11-13T18:00-08:00", field: value}
    message = pt.projects_schedule_task("alpha", 0, "t0", "date task", **arguments)
    assert message == f"REJECTED: {field} needs an explicit UTC offset, e.g. 2026-11-13T18:00-08:00"
    assert pt._store.read("blackboard:project:alpha") == before


@pytest.mark.parametrize("value", ["2026-11-13T18:00-08:00", "2026-11-14T02:00Z", "2026-11-14T02:00+00:00"])
def test_mcp_accepts_explicit_offsets_and_clearing_dates(tmp_path, value):
    pt = _promoted(tmp_path)
    expected = datetime(2026, 11, 14, 2, tzinfo=UTC)
    assert "deadline set" in pt.projects_set_deadline("alpha", value)
    assert datetime.fromisoformat(pt.projects_get("alpha")["target_completion_at"]) == expected
    assert not pt.projects_schedule_task("alpha", 0, "t0", "date task", due_at=value).startswith("REJECTED")
    assert pt._store.read("blackboard:project:alpha")["tasks"][0]["due_at"] == expected.timestamp()
    assert not pt.projects_schedule_task("alpha", 0, "t0", "clear dates").startswith("REJECTED")
    assert pt._store.read("blackboard:project:alpha")["tasks"][0]["due_at"] is None
    assert "deadline set" in pt.projects_set_deadline("alpha", None)
    assert pt.projects_get("alpha")["target_completion_at"] is None

    pt.projects_create("draft", "Draft", "objective")
    assert (
        pt.projects_review_plan(
            "draft",
            "obs",
            value,
            [
                {"text": "t0", "acceptance_criteria": ["c0 passes"]},
                {"text": "t1", "acceptance_criteria": ["c1 passes"]},
            ],
        )["ok"]
        is True
    )


def test_parse_deadline_default_preserves_internal_compatibility():
    from lazytools.projects.intake import parse_deadline

    assert parse_deadline("2026-11-13") == datetime(2026, 11, 13, tzinfo=UTC)
    assert parse_deadline("2026-11-13T18:00") == datetime(2026, 11, 13, 18, tzinfo=UTC)
    assert parse_deadline("not-a-date", require_offset=True) is None


def test_mcp_contract_opened_through_tool_blocks_shortcut_close(tmp_path) -> None:
    # A contract opened through the MCP tool must be seen by the shortcut-close
    # gate on the same store: the closer does the lookup itself.
    from lazybridge.ext.planners import DurableBlackboard

    pt = _promoted(tmp_path)
    opened = pt.projects_open_contract(
        "alpha", 0, "repo", "obs", ["c0 passes"], ["pytest"], risk="low", allowed_effects="files"
    )
    assert isinstance(opened, dict), opened
    assert pt.projects_find_contract("alpha", 0) is not None

    msg = pt.projects_complete_todo("alpha", 0, "looks done to me")
    assert msg.startswith("REJECTED") and "accept()" in msg
    # The existing gate message is returned unchanged; MCP callers get the
    # contract-backed tool name in the advertised description.
    tool = next(t for t in pt.as_tools() if t.name == "projects_complete_todo")
    assert "Tasks with a contract must use projects_close_task." in tool.definition().description
    assert DurableBlackboard(pt._store, plan_id="project:alpha").snapshot().tasks[0]["status"] == "todo"
    # ...and the MCP-level project close refuses too, because the task is still open.
    assert pt.projects_close("alpha").startswith("REJECTED")


def test_mcp_task_without_contract_still_closes_by_shortcut(tmp_path) -> None:
    from lazybridge.ext.planners import DurableBlackboard

    pt = _promoted(tmp_path)
    assert pt.projects_find_contract("alpha", 0) is None
    assert pt.projects_complete_todo("alpha", 0, "verified by hand") == (
        "task 0 marked done (SENZA VERIFICA, no claim): verified by hand"
    )
    task = DurableBlackboard(pt._store, plan_id="project:alpha").snapshot().tasks[0]
    assert task["status"] == "done"
    assert task["result"] == "verified by hand"


@pytest.mark.parametrize("summary", ["", "   \n\t"])
def test_mcp_complete_todo_refuses_empty_summary_without_mutating_state(tmp_path, summary) -> None:
    pt = _promoted(tmp_path)
    before = pt._store.read("blackboard:project:alpha")
    assert pt.projects_complete_todo("alpha", 0, summary) == "REJECTED: a 1-3 sentence summary is required."
    assert pt._store.read("blackboard:project:alpha") == before


@pytest.mark.parametrize("profile", ["core", "full"])
def test_mcp_complete_todo_is_write_gated(tmp_path, profile) -> None:
    from lazytools.mcp_server.server import expand_tools

    db = str(tmp_path / "store.sqlite")
    ro = ProjectsTools(store_db=db, profile=profile)
    rw = ProjectsTools(store_db=db, profile=profile, allow_write=True)
    assert "projects_complete_todo" not in {t.name for t in ro.as_tools()}
    assert "projects_complete_todo" in {t.name for t in rw.as_tools()}
    assert "projects_complete_todo" not in expand_tools([rw], read_only=True)
    assert "projects_complete_todo" in expand_tools([rw], read_only=False)


def test_mcp_accepted_closer_requires_full_write_profile(tmp_path) -> None:
    for profile in ("core", "full"):
        for allow_write in (False, True):
            pt = ProjectsTools(
                store_db=str(tmp_path / f"{profile}-{allow_write}.sqlite"), allow_write=allow_write, profile=profile
            )
            names = {t.name for t in pt.as_tools()}
            assert ("projects_close_accepted_task" in names) == (profile == "full" and allow_write)


def test_mcp_surface_exposes_no_unguarded_task_close_tool(tmp_path) -> None:
    pt = ProjectsTools(store_db=str(tmp_path / "full.sqlite"), allow_write=True, profile="full")
    names = {t.name for t in pt.as_tools()}
    # projects_close is the project lifecycle verb, guarded by unfinished tasks.
    # Every task closer must be explicitly reviewed here, including new names
    # containing close/complete rather than only the old close_task spelling.
    closers = {n for n in names if any(word in n for word in ("mark_done", "complete", "close"))}
    # projects_close_task is the evidence closer: it accepts through verification.accept.
    # projects_complete_todo delegates to the gate that refuses contracted tasks.
    assert closers == {"projects_close", "projects_close_accepted_task", "projects_close_task", "projects_complete_todo"}
    assert pt.projects_close_accepted_task("missing", 0, "missing").startswith("REJECTED:")


def test_mcp_accepted_closer_records_progress(tmp_path) -> None:
    from lazybridge.ext.planners import DurableBlackboard

    from lazytools.projects import verification

    pt = _promoted(tmp_path)
    opened = pt.projects_open_contract("alpha", 0, "r", "obs", ["file exists"], ["pytest"], "low", "files")
    assert isinstance(opened, dict)
    assert verification.claim_verification(pt._store, contract_id=opened["contract_id"], job_id="job")
    assert pt.projects_close_accepted_task("alpha", 0, "job").startswith("REJECTED:")
    verification.start_running(pt._store, "job")
    verification.record_checks(
        pt._store,
        "job",
        checks=[verification.CheckResult(command="pytest", exit_code=0, output_tail="ok")],
        diff_summary="files changed",
    )
    verification.record_review(pt._store, "job", reviewer="reviewer", findings="no issues")
    assert isinstance(pt.projects_accept_verification("job", "operator", "checks passed"), dict)
    before = pt._store.read("blackboard:project:alpha")
    assert pt.projects_close_accepted_task("other", 0, "job").startswith("REJECTED:")
    assert pt._store.read("blackboard:project:alpha") == before
    assert "marked done" in pt.projects_close_accepted_task("alpha", 0, "job")
    assert DurableBlackboard(pt._store, plan_id="project:alpha").snapshot().tasks[0]["status"] == "done"
    assert pt.projects_get("alpha")["last_progress_at"] is not None


def test_mcp_promote_refuses_a_naive_deadline_reviewed_before_offsets_were_required(tmp_path):
    from lazytools.projects import intake as _intake

    pt = _rw(tmp_path)
    pt.projects_create("legacy", "Legacy", "objective")
    subtasks = [
        {"text": "t0", "acceptance_criteria": ["c0 passes"]},
        {"text": "t1", "acceptance_criteria": ["c1 passes"]},
    ]
    naive = "2026-11-13T18:00"
    # A durable review recorded by an older version, digest matching the naive deadline.
    digest = _intake.plan_digest(objective="objective", observable_result="obs", deadline=naive, subtasks=subtasks)
    assert _intake.record_project_review(pt._store, "legacy", reviewed_digest=digest)
    before = pt.projects_get("legacy")
    message = pt.projects_promote("legacy", "obs", naive, subtasks)
    assert message == "REJECTED: deadline needs an explicit UTC offset, e.g. 2026-11-13T18:00-08:00"
    assert pt.projects_get("legacy") == before


def test_touches_overlap_compares_repository_names_case_insensitively() -> None:
    """Review P2 on #461: Owner/Repo and owner/repo are the same checkout."""
    from lazytools.projects.task_fields import touches_overlap

    left = {"repo": "Owner/Repo", "touches": ["src/a/*.py"]}
    assert touches_overlap(left, {"repo": "owner/repo", "touches": ["src/a/x.py"]})
    assert not touches_overlap(left, {"repo": "owner/other", "touches": ["src/a/x.py"]})


def test_touches_overlap_treats_missing_repos_as_the_same_default_checkout() -> None:
    """Review P2 on #461: tasks without `repo` run in the default checkout, so they can overlap."""
    from lazytools.projects.task_fields import touches_overlap

    assert touches_overlap({"touches": ["src/a.py"]}, {"touches": ["src/*.py"]})
    assert not touches_overlap({"touches": ["src/a.py"]}, {"repo": "owner/repo", "touches": ["src/a.py"]})
