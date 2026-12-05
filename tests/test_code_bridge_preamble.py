"""The shared "ask the minimum" preamble reaches writer jobs exactly once, and nothing else."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from lazybridge import Envelope

from lazytools.code_bridge import _cloud, _dispatch_launch, _jobs, _store
from lazytools.code_bridge._dispatch_launch import BridgeLauncher
from lazytools.code_bridge._preamble import WRITER_PREAMBLE, with_writer_preamble
from lazytools.projects.task_service import TaskPrincipal

# Reuse the existing fixtures: a fake engine workspace and a fake cloud CLI.
from test_code_bridge_cloud import _run_cloud, cloud  # noqa: F401
from test_code_bridge_continuations import workspace  # noqa: F401

TASK = "Done-when: tests pass"


def _prompts(workspace, monkeypatch, **options):  # noqa: F811
    calls: list[str] = []

    async def turn(engine, prompt, name, **kwargs):
        engine.finish_turn()
        calls.append(prompt)
        return Envelope(payload="ok")

    monkeypatch.setattr(_jobs, "_run_agent", turn)
    engine = options.pop("engine", "codex")
    result = _jobs.run_job(engine_name=engine, cwd=str(workspace), root=str(workspace.parent), task=TASK,
                           db_path=workspace.parent / "jobs.sqlite", max_continuations=0, **options)
    return calls, result


def test_preamble_text_is_the_agreed_wording():
    assert WRITER_PREAMBLE.startswith("Work autonomously and ask as little as possible. ")
    assert WRITER_PREAMBLE.endswith("with every question in one message and a proposed default for each.")
    assert with_writer_preamble(with_writer_preamble(TASK)).count(WRITER_PREAMBLE) == 1


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_local_writer_prompt_has_preamble_once(workspace, monkeypatch, engine):  # noqa: F811
    calls, result = _prompts(workspace, monkeypatch, engine=engine)
    assert result.status == "done"
    assert calls[0].count(WRITER_PREAMBLE) == 1
    assert calls[0].startswith(WRITER_PREAMBLE) and calls[0].endswith(TASK)
    # The record keeps the operator's own brief.
    store = _store.build_store(workspace.parent / "jobs.sqlite")
    job = _jobs.find_job(store, _store.build_job_registry(store), result.job_id)
    assert job["brief_hash"] == _store.brief_hash(TASK)


@pytest.mark.parametrize(
    "options",
    [
        {"profile": "review"},
        {"profile": "edit-and-run", "intentional_review": True, "launch_mode": "legacy"},
    ],
)
def test_read_only_and_review_prompts_have_no_preamble(workspace, monkeypatch, options):  # noqa: F811
    calls, result = _prompts(workspace, monkeypatch, **options)
    assert result.status == "done"
    assert calls == [TASK]


def test_cloud_writer_prompt_has_preamble_once(cloud):  # noqa: F811
    assert _run_cloud(cloud) == 0
    (call,) = cloud.calls()
    prompt = call["stdin"]
    assert prompt.count(WRITER_PREAMBLE) == 1
    assert prompt == WRITER_PREAMBLE + "\n\n" + _cloud.CLOUD_PREAMBLE + "Add a feature" + _cloud.CLOUD_REPORT_SUFFIX


def test_cloud_review_and_probe_prompts_have_no_preamble():
    assert WRITER_PREAMBLE not in _cloud.cloud_prompt("Review it", writer=False)
    assert _cloud.cloud_prompt("Review it", writer=False).startswith(_cloud.CLOUD_PREAMBLE)


def test_legacy_cloud_prompt_still_round_trips(monkeypatch):
    brief = "Add a feature"
    legacy = _cloud.CLOUD_PREAMBLE + brief + _cloud.CLOUD_REPORT_SUFFIX
    current = _cloud.cloud_prompt(brief)
    assert current != legacy and current.endswith(legacy)
    job = {"objective": brief, "brief_hash": _store.brief_hash(brief), "created_at": 100.0, "env_id": "env"}
    for prompt in (legacy, current):
        monkeypatch.setattr(
            "lazytools.code_bridge._cloud_stop.codex_tasks", lambda **_k: [{"id": "task_e_abc"}], raising=True
        )
        monkeypatch.setattr("lazytools.code_bridge._cloud_stop._credentials", lambda _e: ("tok", "acct"))
        monkeypatch.setattr(
            "lazytools.code_bridge._cloud_stop._request",
            lambda *_a, p=prompt, **_k: {
                "current_user_turn": {"input_items": [
                    {"role": "user", "content": [{"content_type": "text", "text": p}]}]},
                "task": {"created_at": "200"},
            },
        )
        assert _cloud.CodexCloud().find_submission(job, "dispatch-label") == "task_e_abc"


def test_dispatcher_hands_the_bridge_an_unprefixed_brief(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The dispatcher launches through `run`; the bridge adds the preamble, so it must not add it too."""
    commands: list[list[str]] = []
    monkeypatch.setattr(_dispatch_launch, "cloud_repo", lambda _roots, _task: tmp_path)
    monkeypatch.setattr(_dispatch_launch._cloud, "current_branch", lambda _repo: "main")
    monkeypatch.setattr(
        _dispatch_launch.subprocess, "run",
        lambda command, **_k: commands.append(command) or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    principal = TaskPrincipal(actor="code-bridge-dispatch", role="orchestrator", projects=("project",))
    BridgeLauncher(None, principal, "project", repo_roots={"org/repo": tmp_path}).launch_cloud(
        {"repo": "org/repo", "text": "Brief"}, {"engine_family": "codex", "task_id": "project/t", "attempt": 1},
        "a" * 32,
    )
    (command,) = commands
    assert WRITER_PREAMBLE not in command[command.index("--task") + 1]
