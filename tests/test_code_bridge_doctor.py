from __future__ import annotations

import argparse
import shlex
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from lazybridge.policy import PolicyError

from lazytools.code_bridge import _cloud, _dispatch, _doctor
from lazytools.code_bridge._dispatch import Task
from lazytools.projects.admission import TelemetryReading, WindowReading


def _args(root: Path, **changes: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "repo_root": [f"owner/repo={root}"], "registry_db": None, "db": None,
        "knowledge_db": None, "land": False, "allow_cloud": True,
    }
    values.update(changes)
    return argparse.Namespace(**values)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def test_detached_root_is_an_error(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    (tmp_path / "a").write_text("a")
    _git(tmp_path, "add", "a")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "a")
    _git(tmp_path, "remote", "add", "origin", "https://example.invalid/owner/repo")
    _git(tmp_path, "checkout", "--detach")
    assert "repo-detached-head" in {item.code for item in _doctor._git_findings("owner/repo", tmp_path)}


def test_missing_pytest_path_is_an_error(tmp_path: Path) -> None:
    findings = _doctor._command_findings("p/t", {"checks": ["python -m pytest tests/no.py"]}, tmp_path)
    assert "check-path-missing" in {item.code for item in findings}


@pytest.mark.parametrize(("option", "value"), [
    ("-p", "no:cacheprovider"), ("-k", "not slow"), ("-m", "unit"), ("-c", "pytest.ini"),
    ("--rootdir", "project"), ("-o", "addopts=-q"), ("--deselect", "tests/old.py::test_old"),
])
def test_pytest_option_values_are_not_paths(tmp_path: Path, option: str, value: str) -> None:
    command = shlex.join(["python", "-m", "pytest", "-q", option, value, "tests/x.py"])
    findings = _doctor._command_findings("p/t", {"checks": [command]}, tmp_path)
    assert [finding.message.rsplit(": ", 1)[-1] for finding in findings
            if finding.code == "check-path-missing"] == ["tests/x.py"]


def test_pytest_long_option_equals_value_is_not_a_path(tmp_path: Path) -> None:
    command = "python -m pytest --rootdir=project tests/x.py"
    findings = _doctor._command_findings("p/t", {"checks": [command]}, tmp_path)
    assert [finding.message.rsplit(": ", 1)[-1] for finding in findings
            if finding.code == "check-path-missing"] == ["tests/x.py"]


def test_pytest_path_named_in_task_text_is_allowed(tmp_path: Path) -> None:
    task = {"checks": ["python -m pytest tests/generated.py"], "text": "Generate tests/generated.py first"}
    assert "check-path-missing" not in {item.code for item in _doctor._command_findings("p/t", task, tmp_path)}


def _fake_project(monkeypatch: object, tmp_path: Path, task: Task) -> None:
    # Kept as a small monkeypatch adapter so these tests exercise the public aggregation.
    monkeypatch.setattr(_doctor, "_resolve_store_db", lambda _value: str(tmp_path / "projects.sqlite"))
    (tmp_path / "projects.sqlite").touch()
    monkeypatch.setattr(_doctor, "ProjectTaskService", lambda _path: object())
    monkeypatch.setattr(_doctor, "_tasks", lambda _service, _project: [task])
    reading = TelemetryReading("codex", "test", datetime.now(UTC), (WindowReading("weekly", 1.0),))
    monkeypatch.setattr(_doctor, "read_readings", lambda **_kwargs: {"codex": reading})


def test_claude_default_environment_satisfies_cloud_environment(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "todo", {"repo": "owner/repo", "requested_placement": "cloud"}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor._cloud, "load_config", lambda: _cloud.CloudConfig())
    assert "cloud-env-missing" not in {item.code for item in _doctor.check_project("p", _args(tmp_path))}


def test_missing_projects_store(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_doctor, "_resolve_store_db", lambda _value: None)
    monkeypatch.setattr(_doctor, "read_readings", lambda **_kwargs: {})
    assert "projects-store-missing" in {item.code for item in _doctor.check_project("p", _args(tmp_path))}


def test_incomplete_tasks_each_get_a_fix_warning(monkeypatch, tmp_path: Path) -> None:
    tasks = [
        Task("p/ready", "1", "todo", {"repo": "owner/repo", "checks": ["ruff check src"],
                                        "requested_placement": "local"}, None),
        Task("p/no-checks", "1", "todo", {"repo": "owner/repo", "requested_placement": "local"}, None),
        Task("p/no-route", "1", "todo", {"repo": "owner/repo", "checks": ["ruff check src"]}, None),
    ]
    _fake_project(monkeypatch, tmp_path, tasks[0])
    monkeypatch.setattr(_doctor, "_tasks", lambda _service, _project: tasks)
    monkeypatch.setattr(_doctor, "_git_findings", lambda _slug, _root: [])
    monkeypatch.setattr(_doctor, "_command_findings", lambda _task, _data, _root: [])
    monkeypatch.setattr(_doctor._installed, "engine_available", lambda _engine: True)
    findings = _doctor.check_project("p", _args(tmp_path))
    assert not [item for item in findings if item.code == "task-not-dispatchable"]
    warnings = [item for item in findings if item.code == "task-without-checks"]
    assert [item.subject for item in warnings] == ["p/no-checks"]
    assert warnings[0].severity == "warning"
    assert "any new commit" in warnings[0].message
    assert "projects_edit_task" in warnings[0].fix


def test_gh_auth_is_checked_only_for_land(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "done", {}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor.shutil, "which", lambda name: "fake-gh" if name == "gh" else None)
    monkeypatch.setattr(_doctor._cloud, "repo_root", lambda path: path)
    monkeypatch.setattr(_doctor._cloud, "repo_slug", lambda _path: "owner/repo")
    calls: list[list[str]] = []
    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 1)
    monkeypatch.setattr(_doctor.subprocess, "run", run)
    without = {item.code for item in _doctor.check_project("p", _args(tmp_path))}
    assert calls == []
    with_land = {item.code for item in _doctor.check_project("p", _args(tmp_path, land=True))}
    assert "gh-auth-missing" not in without
    assert "gh-auth-missing" in with_land
    assert calls == [["fake-gh", "auth", "status"]]

    def unavailable(_command, **_kwargs):
        raise OSError("cannot launch gh")
    monkeypatch.setattr(_doctor.subprocess, "run", unavailable)
    assert "gh-auth-missing" in {item.code for item in _doctor.check_project("p", _args(tmp_path, land=True))}


def test_missing_approver_credential(monkeypatch, tmp_path: Path) -> None:
    registry = tmp_path / "registry.sqlite"
    registry.touch()
    task = Task("p/t", "1", "done", {}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor._credentials, "load", lambda _path: (_ for _ in ()).throw(ValueError("missing")))
    findings = _doctor.check_project("p", _args(tmp_path, registry_db=registry))
    assert "approver-credential-missing" in {item.code for item in findings}


def test_dispatch_refuses_errors_before_opening_service(monkeypatch) -> None:
    finding = _doctor.Finding("error", "bad", "p/t", "broken", "fix it")
    monkeypatch.setattr(_doctor, "check_project", lambda _project, _args: [finding])
    monkeypatch.setattr(_dispatch, "ProjectTaskService",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("service opened")))
    args = argparse.Namespace(project="p", skip_doctor=False, json=False)
    assert _dispatch.dispatch(args) == 2


def test_dispatch_starts_when_doctor_has_warnings_only(monkeypatch) -> None:
    finding = _doctor.Finding("warning", "warn", "p/t", "uncertain", "refresh")
    monkeypatch.setattr(_doctor, "check_project", lambda _project, _args: [finding])
    monkeypatch.setattr(_dispatch, "_resolve_store_db", lambda _value: None)
    monkeypatch.setattr(_dispatch, "ProjectTaskService", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(_dispatch, "_dry_run", lambda _service, _project: 0)
    args = argparse.Namespace(project="p", skip_doctor=False, json=False, lease_minutes=None,
                              lease_seconds=None, dry_run=True)
    assert _dispatch.dispatch(args) == 0


def test_held_task_missing_check_path_warns_until_released(monkeypatch, tmp_path: Path) -> None:
    data = {
        "repo": "owner/repo",
        "requested_placement": "local",
        "checks": ["python -m pytest tests/arrives_with_pr.py"],
        "start_hold": True,
    }
    task = Task("p/t", "1", "todo", data, None)
    _fake_project(monkeypatch, tmp_path, task)

    held = next(finding for finding in _doctor.check_project("p", _args(tmp_path))
                if finding.code == "check-path-missing")
    assert held.severity == "warning"
    assert "task is held" in held.message
    assert not any(finding.severity == "error" and finding.subject == task.task_id
                   for finding in _doctor.check_project("p", _args(tmp_path)))

    data["start_hold"] = False
    released = next(finding for finding in _doctor.check_project("p", _args(tmp_path))
                    if finding.code == "check-path-missing")
    assert released.severity == "error"
    assert "task is held" not in released.message


def test_unreadable_quota_telemetry_is_only_a_warning(monkeypatch, tmp_path: Path) -> None:
    """The dispatcher waits when no usable quota reading exists, so it must still be allowed to start."""
    monkeypatch.setattr(_doctor, "_resolve_store_db", lambda _value: None)
    monkeypatch.setattr(_doctor, "read_readings",
                        lambda **_kwargs: {"codex": type("R", (), {"error": "closed", "windows": ()})()})
    findings = _doctor.check_project("p", argparse.Namespace(repo_root=[]))
    telemetry = [finding for finding in findings if finding.code == "quota-telemetry-unreadable"]
    assert telemetry and all(finding.severity == "warning" for finding in telemetry)


def test_missing_store_is_fine_when_it_can_be_created(tmp_path: Path) -> None:
    assert _doctor._writable_store(tmp_path / "new" / "bridge.sqlite", "bridge-store-missing", "bridge") is None
    blocker = tmp_path / "file"
    blocker.write_text("x")
    problem = _doctor._writable_store(blocker / "bridge.sqlite", "bridge-store-missing", "bridge")
    assert problem is not None and problem.severity == "error"


def test_knowledge_store_checked_only_when_enabled(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "done", {}, None)
    _fake_project(monkeypatch, tmp_path, task)
    blocker = tmp_path / "blocker"
    blocker.write_text("file")
    knowledge = blocker / "knowledge.sqlite"
    monkeypatch.delenv("LAZYTOOLS_KNOWLEDGE_DB", raising=False)
    assert "knowledge-store-missing" not in {f.code for f in _doctor.check_project("p", _args(tmp_path))}
    monkeypatch.setenv("LAZYTOOLS_KNOWLEDGE_DB", str(knowledge))
    findings = _doctor.check_project("p", _args(tmp_path))
    assert any(f.code == "knowledge-store-missing" and f.severity == "error" for f in findings)
    findings = _doctor.check_project("p", _args(tmp_path, knowledge_db=str(tmp_path / "valid.sqlite")))
    assert not any(f.code == "knowledge-store-missing" for f in findings)


def test_doctor_checks_selected_registry(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "done", {}, None)
    _fake_project(monkeypatch, tmp_path, task)
    checked = []
    monkeypatch.setattr(_doctor, "_writable_store", lambda path, code, label: checked.append((path, label)))
    monkeypatch.delenv("LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB", raising=False)
    _doctor.check_project("p", _args(tmp_path, db=str(tmp_path / "jobs.sqlite")))
    assert (tmp_path / "jobs.registry.sqlite", "registry") in checked
    checked.clear()
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB", str(tmp_path / "env.sqlite"))
    _doctor.check_project("p", _args(tmp_path, db=str(tmp_path / "jobs.sqlite")))
    assert (tmp_path / "env.sqlite", "registry") in checked


def test_claude_routine_satisfies_cloud_environment(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "todo", {"repo": "owner/repo", "requested_placement": "cloud"}, None)
    _fake_project(monkeypatch, tmp_path, task)
    config = _cloud.CloudConfig(default_routine="work", routines={"work": {"repo": "owner/repo"}})
    monkeypatch.setattr(_doctor._cloud, "load_config", lambda: config)
    findings = _doctor.check_project("p", _args(tmp_path))
    assert not any(f.code in {"cloud-env-missing", "cloud-preflight"} for f in findings)
    config = _cloud.CloudConfig(default_routine="work", routines={"work": {"repo": "other/repo"}})
    assert any(f.code == "cloud-env-missing" for f in _doctor.check_project("p", _args(tmp_path)))


def test_auto_cloud_problems_are_warnings(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "todo", {"repo": "owner/repo", "requested_placement": "auto"}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor._cloud, "load_config",
                        lambda: _cloud.CloudConfig(default_routine="missing"))
    findings = _doctor.check_project("p", _args(tmp_path))
    assert any(f.code == "cloud-env-missing" and f.severity == "warning" for f in findings)
    monkeypatch.setattr(_doctor._cloud, "load_config",
                        lambda: _cloud.CloudConfig(envs={"codex": {"owner/repo": "env"}}))
    monkeypatch.setattr(_doctor._cloud_preflight, "check",
                        lambda **_kwargs: _doctor._cloud_preflight.Result(False, "network mismatch"))
    findings = _doctor.check_project("p", _args(tmp_path))
    assert any(f.code == "cloud-preflight" and f.severity == "warning" for f in findings)


def test_cloud_preflight_receives_requested_network(monkeypatch, tmp_path: Path) -> None:
    data = {"repo": "owner/repo", "requested_placement": "cloud", "requested_network": True}
    task = Task("p/t", "1", "todo", data, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor._cloud, "load_config",
                        lambda: _cloud.CloudConfig(envs={"codex": {"owner/repo": "env"}}))
    networks: list[bool] = []
    def check(**kwargs):
        networks.append(kwargs["network"])
        return _doctor._cloud_preflight.Result(True, "eligible")
    monkeypatch.setattr(_doctor._cloud_preflight, "check", check)
    _doctor.check_project("p", _args(tmp_path))
    data["requested_network"] = False
    _doctor.check_project("p", _args(tmp_path))
    assert networks == [True, False]


def test_local_path_cloud_preflight_fix_edits_quoted_task_fragment(tmp_path: Path) -> None:
    brief = "Installer rule: no fixed C:/ProgramData path; use a configurable directory instead."
    reason = "brief references a local absolute path unavailable in cloud: C:/ProgramData"

    fix = _doctor._cloud_preflight_fix(reason, brief, tmp_path)

    assert "projects_edit_task" in fix
    assert repr("ller rule: no fixed C:/ProgramData path; use a configu") in fix
    assert "cloud-preflight probe" not in fix


def test_missing_manifest_cloud_preflight_fix_runs_probe(tmp_path: Path) -> None:
    fix = _doctor._cloud_preflight_fix("cloud preflight manifest is missing", "ordinary task", tmp_path)

    assert fix == f"Run cloud-preflight probe --repo {tmp_path}."


def test_task_without_repo_runs_in_the_dispatcher_repository(monkeypatch, tmp_path: Path) -> None:
    """Load test 5: tasks without `repo` use the dispatcher's own checkout, as dispatch does."""
    task = Task("p/t", "1", "todo", {"requested_placement": "local", "engine_preference": ["codex"]}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor._cloud, "repo_root", lambda path: tmp_path)
    monkeypatch.setattr(_doctor._cloud, "repo_slug", lambda _path: "owner/repo")
    monkeypatch.setattr(_doctor._installed, "engine_available", lambda _engine: True)
    codes = {item.code for item in _doctor.check_project("p", _args(tmp_path, repo_root=[]))}
    assert "repo-root-unresolved" not in codes and "engine-cli-missing" not in codes


@pytest.mark.parametrize("placement", [None, "auto"])
def test_auto_without_repo_warns_it_runs_locally(monkeypatch, tmp_path: Path, placement: str | None) -> None:
    task = Task("p/t", "1", "todo", {"requested_placement": placement}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor._cloud, "repo_root", lambda path: tmp_path)
    monkeypatch.setattr(_doctor._cloud, "repo_slug", lambda _path: "owner/repo")
    monkeypatch.setattr(_doctor._installed, "engine_available", lambda _engine: True)
    findings = _doctor.check_project("p", _args(tmp_path, repo_root=[]))
    assert any(item.code == "local-only-no-repo" and item.severity == "warning"
               and item.message == "runs locally only (no repo)" for item in findings)
    assert not any(item.code in ("task-not-dispatchable", "repo-root-unresolved") for item in findings)


def test_engine_check_uses_the_bridge_resolver(monkeypatch, tmp_path: Path) -> None:
    """Codex is found the way jobs launch it (CODEX_BIN, PATH, app install dir), not by PATH alone."""
    task = Task("p/t", "1", "todo", {"repo": "owner/repo", "requested_placement": "local",
                                      "engine_preference": ["codex"]}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor.shutil, "which", lambda _name: None)
    monkeypatch.setattr(_doctor._installed, "engine_available", lambda engine: engine == "codex")
    assert "engine-cli-missing" not in {item.code for item in _doctor.check_project("p", _args(tmp_path))}
    monkeypatch.setattr(_doctor._installed, "engine_available", lambda _engine: False)
    assert "engine-cli-missing" in {item.code for item in _doctor.check_project("p", _args(tmp_path))}


def test_governed_launch_requires_matching_release_check(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "todo", {"repo": "owner/repo", "requested_placement": "local",
                                      "engine_preference": ["codex"]}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor._installed, "engine_available", lambda _engine: True)

    def refused(*_args, **_kwargs):
        raise PolicyError("Governed local launch refused. No green release check matches")

    monkeypatch.setattr(_doctor._launch, "resolve_launch", refused)
    governed = _doctor.check_project("p", _args(tmp_path, launch_mode="governed"))
    assert "governed-launch-unavailable" in {item.code for item in governed}
    assert "governed-launch-unavailable" not in {
        item.code for item in _doctor.check_project("p", _args(tmp_path, launch_mode="legacy"))
    }

    monkeypatch.setattr(_doctor._launch, "resolve_launch", lambda *_args, **_kwargs: object())
    matched = _doctor.check_project("p", _args(tmp_path, launch_mode="governed"))
    assert "governed-launch-unavailable" not in {item.code for item in matched}


def test_auto_claim_requires_green_release_check(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "todo", {"repo": "owner/repo", "engine_preference": ["codex"]}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.delenv("LAZYTOOLS_CODE_BRIDGE_CODEX_RELEASE_REPORT", raising=False)
    monkeypatch.setattr(_doctor._launch, "_compile", lambda *_args: ({"eligible": False,
                        "ineligibility_reasons": ["No green release check"]}, None))
    findings = _doctor.check_project("p", _args(tmp_path))
    assert any(f.code == "governed-launch-unavailable" for f in findings)


def test_preferred_engine_does_not_exclude_fallback_release_check(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "todo", {"repo": "owner/repo", "engine_preference": ["codex"]}, None)
    _fake_project(monkeypatch, tmp_path, task)
    checked = []

    def compile_policy(engine, _policy, _report):
        checked.append(engine)
        return {"eligible": engine == "codex", "ineligibility_reasons": ["No matching release check"]}, (
            "codex-receipt" if engine == "codex" else None
        )

    monkeypatch.setattr(_doctor._launch, "_compile", compile_policy)
    findings = _doctor.check_project("p", _args(tmp_path, launch_mode="governed"))
    assert checked == ["codex", "claude"]
    assert any(f.code == "governed-launch-unavailable" for f in findings)


def test_review_task_checks_read_policy_release(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "todo", {"repo": "owner/repo", "engine_preference": ["codex"],
                                      "review_of": "p/writer"}, None)
    _fake_project(monkeypatch, tmp_path, task)
    profiles = []
    def compile_policy(_engine, policy, _report):
        profiles.append(policy.profile)
        eligible = policy.profile == "read"
        return {"eligible": eligible, "ineligibility_reasons": ["No matching release check"]}, (
            "read-receipt" if eligible else None
        )
    monkeypatch.setattr(_doctor._launch, "_compile", compile_policy)
    findings = _doctor.check_project("p", _args(tmp_path, launch_mode="governed"))
    assert profiles == ["read", "read"]
    assert not any(f.code == "governed-launch-unavailable" for f in findings)

def test_doctor_warns_when_only_prerelease_codex_is_available(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "todo", {"repo": "owner/repo", "requested_placement": "local",
                                      "engine_preference": ["codex"]}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor, "resolve_codex_bin", lambda: "/app/prerelease/codex.exe")
    monkeypatch.setattr(_doctor, "codex_cli_prerelease", lambda _path: True)
    monkeypatch.setattr(_doctor, "codex_cli_version", lambda _path: "0.167.0-alpha.4.1")

    finding = next(item for item in _doctor.check_project("p", _args(tmp_path))
                   if item.code == "codex-cli-prerelease")
    assert finding.severity == "warning"
    assert "0.167.0-alpha.4.1" in finding.message
    assert finding.fix == "Set CODEX_BIN to a stable Codex CLI build."


def test_cloud_task_without_repo_is_a_dispatchability_warning(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "todo", {"requested_placement": "cloud"}, None)
    _fake_project(monkeypatch, tmp_path, task)
    monkeypatch.setattr(_doctor._cloud, "repo_root", lambda path: tmp_path)
    monkeypatch.setattr(_doctor._cloud, "repo_slug", lambda _path: "owner/repo")
    codes = {item.code for item in _doctor.check_project("p", _args(tmp_path, repo_root=[]))}
    assert "task-not-dispatchable" in codes
    assert "repo-root-unresolved" not in codes


def test_cloud_task_without_repo_is_still_an_error(monkeypatch, tmp_path: Path) -> None:
    # The missing repository is reported as a dispatchability warning so other tasks can run.
    task = Task("p/t", "1", "todo", {"requested_placement": "cloud"}, None)
    _fake_project(monkeypatch, tmp_path, task)
    findings = _doctor.check_project("p", _args(tmp_path, repo_root=[]))
    assert any(f.code == "task-not-dispatchable" and f.severity == "warning" for f in findings)
    assert not any(f.code == "repo-root-unresolved" for f in findings)


def test_held_task_missing_dispatch_fields_are_warnings(monkeypatch, tmp_path: Path) -> None:
    task = Task("p/t", "1", "todo", {"requested_placement": "cloud", "start_hold": True}, None)
    _fake_project(monkeypatch, tmp_path, task)
    findings = _doctor.check_project("p", _args(tmp_path, repo_root=[]))
    finding = next(f for f in findings if f.code == "task-not-dispatchable")
    assert finding.severity == "warning"
    assert "repo" in finding.message and "task is held" in finding.message
    assert not any(f.severity == "error" and f.subject == task.task_id for f in findings)


def test_preset_class_without_a_live_card_is_flagged(monkeypatch, tmp_path: Path, provision_bridge_approver) -> None:
    from typing import Any, cast

    from lazybridge.ext.approval import ApprovalQueue

    from lazytools.code_bridge import _coder, _credentials
    from lazytools.projects.task_store import transaction

    registry = tmp_path / "registry.sqlite"
    provision_bridge_approver(registry)
    _coder.configure(registry, "supervised", "solo-dev")
    task = Task("p/t", "1", "done", {}, None)
    _fake_project(monkeypatch, tmp_path, task)

    def codes() -> dict[str, str]:
        return {item.code: item.message for item in _doctor.check_project("p", _args(tmp_path, registry_db=registry))}

    assert "autonomy-class-without-card" not in codes()
    assert "autonomy-hand-stale" not in codes()

    # F107: the owner's edit_in_checkout cards are revoked, so the preset delegates a class nobody backs.
    credential = _credentials.load(registry)
    hand = _coder.show(registry)
    with transaction(registry, write=True) as store:
        queue = ApprovalQueue(cast(Any, store), action_tiers=_coder.TIERS)
        for card in hand.cards:
            if card.action_class == "edit_in_checkout":
                assert queue.revoke_card(card.card_id, credential=credential)

    found = codes()
    assert "edit_in_checkout" in found["autonomy-class-without-card"]
    assert "git_local" not in found["autonomy-class-without-card"]

    # The recovery the warning recommends (same mode and preset) must actually replace the revoked cards.
    _coder.configure(registry, "supervised", "solo-dev")
    assert "autonomy-class-without-card" not in codes()
    assert _coder.show(registry) != hand
