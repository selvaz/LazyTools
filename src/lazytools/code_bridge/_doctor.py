"""Pre-dispatch validation for a projects task graph.

This module deliberately only reads project and bridge state.  In particular it
does not create stores, claim tasks, or contact a cloud provider.
"""
from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from lazybridge.policy import PolicyError

from lazytools.code_bridge import (
    _cloud,
    _cloud_preflight,
    _coder,
    _concurrency,
    _credentials,
    _installed,
    _launch,
    _registry,
    _store,
)
from lazytools.code_bridge._dispatch import (
    TERMINAL,
    _cloud_environments,
    _tasks,
    dispatch_missing_fields,
    local_only_without_repo,
)
from lazytools.connectors.code_support._codex import codex_cli_prerelease, codex_cli_version, resolve_codex_bin
from lazytools.connectors.projects.tools import _resolve_store_db
from lazytools.projects.quota_telemetry import CLAUDE_LOGIN_FIX
from lazytools.projects.task_service import ProjectTaskService
from lazytools.routing.live import read_readings


@dataclass(frozen=True)
class Finding:
    severity: Literal["error", "warning"]
    code: str
    subject: str
    message: str
    fix: str

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


def _finding(severity: Literal["error", "warning"], code: str, subject: str,
             message: str, fix: str) -> Finding:
    return Finding(severity, code, subject, message, fix)


def _held_task_warnings(findings: list[Finding], held_task_ids: set[str]) -> list[Finding]:
    """Demote findings scoped to tasks that dispatch cannot currently start."""
    return [
        Finding("warning", finding.code, finding.subject, f"task is held; {finding.message}", finding.fix)
        if finding.subject in held_task_ids else finding
        for finding in findings
    ]


def _claude_auth_finding(active: list[Any], readings: Mapping[str, Any]) -> Finding | None:
    reading = readings.get("claude_code")
    if reading is None or not str(reading.error or "").startswith("claude_auth_expired:"):
        return None
    claude_needed = any(
        task.data.get("review_of") or bool({"claude", "claude_code"} & set(
            (task.data.get("engine_preference"),)
            if isinstance(task.data.get("engine_preference"), str)
            else (task.data.get("engine_preference") or ("codex", "claude"))
        ))
        for task in active
    )
    return _finding(
        "error" if claude_needed else "warning", "claude-auth-expired", "claude",
        str(reading.error), CLAUDE_LOGIN_FIX,
    )


def _engine_name(engine: str) -> str:
    """Router names (claude_code) and bridge names (claude) for the same engine."""
    return "claude" if engine in {"claude_code", "claude"} else engine


def _cloud_preflight_fix(reason: str, brief: str, root: Path) -> str:
    if "brief references a local absolute path unavailable in cloud" not in reason:
        return f"Run cloud-preflight probe --repo {root}."
    match = _cloud_preflight._LOCAL_PATH.search(brief)
    if match is None:
        return "Use projects_edit_task to remove or replace the local absolute path in the task text."
    context = 20
    start = max(0, match.start() - context)
    end = min(len(brief), match.end() + context)
    fragment = brief[start:end].replace("\n", " ")
    return f"Use projects_edit_task to edit the task text near {fragment!r}, removing or replacing the local absolute path."


def _mappings(args: argparse.Namespace) -> tuple[dict[str, Path], list[Finding]]:
    roots: dict[str, Path] = {}
    findings: list[Finding] = []
    for value in getattr(args, "repo_root", []) or []:
        slug, separator, raw = str(value).partition("=")
        if not separator or not slug or not raw:
            findings.append(_finding("error", "repo-root-format", str(value),
                "repository mapping must be SLUG=PATH", "Pass --repo-root owner/name=/checkout."))
        else:
            roots[slug.casefold()] = Path(raw).expanduser().resolve()
    return roots, findings


def _git_findings(slug: str, root: Path) -> list[Finding]:
    subject = slug or str(root)
    if not root.is_dir():
        return [_finding("error", "repo-root-missing", subject, f"repository root does not exist: {root}",
                         "Correct --repo-root or create the checkout.")]
    def git(*argv: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(root), *argv], text=True, capture_output=True, check=False)
    if git("rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
        return [_finding("error", "repo-not-git", subject, f"not a git checkout: {root}",
                         "Clone the repository and map that checkout.")]
    result: list[Finding] = []
    if git("symbolic-ref", "--quiet", "--short", "HEAD").returncode:
        result.append(_finding("error", "repo-detached-head", subject, f"checkout is on a detached HEAD: {root}",
                               "Check out the base branch before dispatching."))
    if git("remote", "get-url", "origin").returncode:
        result.append(_finding("error", "repo-origin-missing", subject, f"checkout has no origin remote: {root}",
                               "Add the repository's origin remote."))
    return result


def _command_findings(task_id: str, task: dict[str, Any], root: Path) -> list[Finding]:
    findings: list[Finding] = []
    text = str(task.get("text") or "")
    for command in task.get("checks", []) or []:
        try:
            words = shlex.split(str(command), posix=os.name != "nt")
        except ValueError as exc:
            findings.append(_finding("error", "check-invalid", task_id, f"cannot parse check {command!r}: {exc}",
                                     "Correct the task's checks command."))
            continue
        if not words:
            continue
        executable = words[0].strip('"')
        exists = ((root / executable).is_file() if any(mark in executable for mark in ("/", "\\"))
                  else shutil.which(executable) is not None)
        if not exists:
            findings.append(_finding("error", "check-executable-missing", task_id,
                f"check executable is unavailable: {executable}", f"Install {executable} or correct the check."))
        pytest_at = next((i for i, word in enumerate(words) if Path(word.strip('"')).name in {"pytest", "pytest.exe"}), None)
        if pytest_at is None and len(words) >= 3 and words[1:3] == ["-m", "pytest"]:
            pytest_at = 2
        if pytest_at is None:
            continue
        options_with_value = {
            "-p", "-k", "-m", "-c", "--rootdir", "--deselect", "--maxfail", "--tb",
            "--capture", "--basetemp", "-o", "--override-ini",
        }
        skip_value = False
        for raw in words[pytest_at + 1:]:
            if skip_value:
                skip_value = False
                continue
            if raw in options_with_value:
                skip_value = True
                continue
            if raw.startswith("-"):
                continue
            path_text = raw.split("::", 1)[0]
            if not path_text or (root / path_text).exists() or path_text in text:
                continue
            findings.append(_finding("error", "check-path-missing", task_id,
                f"pytest path does not exist in {root}: {path_text}",
                "Correct the check path, or name that exact generated path in the task text (F62)."))
    return findings


def _writable_store(path: Path, code: str, label: str) -> Finding | None:
    if not path.exists():
        # Stores are created on first use: a missing store is fine when its folder can hold it.
        parent = next((folder for folder in (path.parent, *path.parent.parents) if folder.exists()), None)
        if parent is not None and parent.is_dir() and os.access(parent, os.W_OK):
            return None
        return _finding("error", code, label, f"store does not exist and cannot be created: {path}",
                        "Create its folder and give the dispatcher write access.")
    if not path.is_file() or not os.access(path, os.R_OK | os.W_OK) or not os.access(path.parent, os.W_OK):
        return _finding("error", code, label, f"store is not readable and writable: {path}",
                        "Give the dispatcher read/write access to the store and its directory.")
    return None


def check_project(project: str, args: argparse.Namespace) -> list[Finding]:
    """Return every problem known before any task is claimed."""
    findings: list[Finding] = []
    roots, malformed = _mappings(args)
    findings.extend(malformed)
    projects_raw = _resolve_store_db(None)
    projects_path = Path(projects_raw).expanduser().resolve() if projects_raw else None
    tasks: list[Any]
    if projects_path is None:
        findings.append(_finding("warning", "projects-store-missing", "projects", "no persistent projects store is configured",
                                 "Set LAZYTOOLS_PROJECTS_STORE_DB."))
        tasks = []
    else:
        store_problem = _writable_store(projects_path, "projects-store-missing", "projects")
        if store_problem:
            findings.append(store_problem)
            tasks = []
        else:
            try:
                tasks = _tasks(ProjectTaskService(str(projects_path)), project)
            except Exception as exc:
                findings.append(_finding("error", "project-unreadable", project, str(exc),
                                         "Verify the project id and projects store."))
                tasks = []

    active = [task for task in tasks if task.status not in TERMINAL]
    local_engines = [
        task.data.get("engine_preference") or ("codex", "claude")
        for task in active
        if (local_only_without_repo(task.data)
            or str(task.data.get("requested_placement") or task.data.get("effective_placement") or "local") == "local")
    ]
    needs_codex = any(
        "codex" in ((engines,) if isinstance(engines, str) else engines) for engines in local_engines
    )
    codex_bin = resolve_codex_bin() if needs_codex else None
    if codex_bin and codex_cli_prerelease(codex_bin):
        version = codex_cli_version(codex_bin) or "unknown"
        findings.append(_finding(
            "warning", "codex-cli-prerelease", "codex", f"only a prerelease Codex CLI is available: {version}",
            "Set CODEX_BIN to a stable Codex CLI build.",
        ))
    task_names = {task.task_id.rsplit("/", 1)[-1] for task in tasks}
    config = _cloud.load_config()
    try:
        cwd_slug = _cloud.repo_slug(_cloud.repo_root(Path.cwd())).casefold()
    except (OSError, ValueError, _cloud.CloudError):
        cwd_slug = ""
    checked_roots: set[tuple[str, Path]] = set()
    for task in active:
        data = task.data
        if local_only_without_repo(data):
            findings.append(_finding(
                "warning", "local-only-no-repo", task.task_id, "runs locally only (no repo)",
                "Set repo to allow cloud placement.",
            ))
        missing = dispatch_missing_fields(data)
        if missing:
            fields = ", ".join(missing)
            findings.append(_finding(
                "warning", "task-not-dispatchable", task.task_id,
                f"task has missing or invalid dispatcher fields: {fields}",
                f"Use projects_edit_task to correct: {fields}.",
            ))
        if not data.get("checks"):
            findings.append(_finding(
                "warning", "task-without-checks", task.task_id,
                "task has no checks; any new commit would mark it done",
                "Use projects_edit_task to add checks that verify the work.",
            ))
        slug = str(data.get("repo") or "")
        root = roots.get(slug.casefold())
        requested = str(data.get("requested_placement") or data.get("effective_placement") or "local")
        # Tasks without a repo run in the dispatcher's checkout unless they explicitly request cloud.
        if root is None and cwd_slug and (cwd_slug == slug.casefold() or (
            not slug and (requested != "cloud" or local_only_without_repo(data))
        )):
            root = Path.cwd().resolve()
        if root is None:
            if "repo" not in missing:
                findings.append(_finding("error", "repo-root-unresolved", task.task_id,
                    f"no local root resolves for repository {slug or '(missing slug)'}",
                    "Pass --repo-root SLUG=PATH (or run from that repository)."))
        else:
            key = (slug, root)
            if key not in checked_roots:
                findings.extend(_git_findings(slug, root))
                checked_roots.add(key)
            findings.extend(_command_findings(task.task_id, data, root))
            launch_mode = getattr(args, "launch_mode", None) or "auto"
            if launch_mode != "legacy":
                if launch_mode == "auto":
                    launch_mode = "governed"  # Dispatcher launches carry a task claim.
                profile = str(data.get("requested_profile") or "default")
                network = "on" if data.get("requested_network") else "off"
                # Preference ranks engines; it does not prevent the router from falling back.
                for engine in ("codex", "claude"):
                    try:
                        _launch.resolve_launch(_engine_name(str(engine)), root, profile, network, launch_mode,
                                               review=bool(data.get("review_of")))
                    except PolicyError as exc:
                        if "Governed local launch refused" in str(exc):
                            findings.append(_finding(
                                "error", "governed-launch-unavailable", task.task_id, str(exc),
                                "Pass --launch-mode legacy or record a matching green release check.",
                            ))
                            break
        for dependency in data.get("dependency_ids", []) or []:
            name = str(dependency).rsplit("/", 1)[-1]
            if name not in task_names:
                findings.append(_finding("error", "dependency-missing", task.task_id,
                    f"dependency names no task in project: {dependency}", "Correct or create the dependency task."))
        placement = str(data.get("requested_placement") or data.get("effective_placement") or "local")
        cloud_allowed = placement == "cloud" or (placement == "auto" and getattr(args, "allow_cloud", True))
        if cloud_allowed and slug:
            environments, errors = _cloud_environments(slug, config)
            env_id = environments.get("codex")
            if not environments:
                findings.append(_finding("warning" if placement == "auto" else "error", "cloud-env-missing", task.task_id,
                    f"no cloud environment is available for {slug}: {' | '.join(errors)}",
                    "Configure a Codex environment or a Claude routine for this repository."))
            elif env_id and root is not None:
                result = _cloud_preflight.check(repo=slug, env_id=env_id, brief=str(data.get("text") or ""), root=root,
                                                network=data.get("requested_network", False))
                severity: Literal["error", "warning"] = (
                    "warning" if placement == "auto" or "manifest is missing" in result.reason
                    or len(environments) > 1 else "error"
                )
                if not result.eligible:
                    findings.append(_finding(severity, "cloud-preflight", task.task_id, result.reason,
                                             _cloud_preflight_fix(result.reason, str(data.get("text") or ""), root)))
        if placement == "local" or local_only_without_repo(data):
            engines = data.get("engine_preference") or ("codex", "claude")
            if isinstance(engines, str):
                engines = (engines,)
            if not any(_installed.engine_available(_engine_name(str(engine))) for engine in engines):
                findings.append(_finding("error", "engine-cli-missing", task.task_id,
                    f"none of the router's engine CLIs is installed: {', '.join(map(str, engines))}",
                    "Install Codex or Claude Code, or change engine_preference."))

    slot_dir = _concurrency.load_config().slot_dir
    slot_anchor = slot_dir if slot_dir.exists() else next((parent for parent in slot_dir.parents if parent.exists()), slot_dir)
    if not slot_anchor.is_dir() or not os.access(slot_anchor, os.W_OK):
        findings.append(_finding("error", "slot-dir-unwritable", str(slot_dir), "local engine slot directory is not writable",
                                 "Create it and grant the dispatcher write access."))
    from lazytools.code_bridge._mcp_knowledge import DB_ENV_VAR

    db = getattr(args, "db", None)
    registry_path = Path(_registry.isolated_path(Path(db) if db else None, getattr(args, "registry_db", None))
                         or _registry._registry_path() or "")
    bridge_path = Path(getattr(args, "db", None) or _store.default_db_path()).expanduser().resolve()
    stores = [(bridge_path, "bridge-store-missing", "bridge"),
              (registry_path, "registry-store-missing", "registry")]
    knowledge_db = getattr(args, "knowledge_db", None) or os.environ.get(DB_ENV_VAR)
    if knowledge_db:
        knowledge_path = Path(knowledge_db).expanduser().resolve()
        stores.append((knowledge_path, "knowledge-store-missing", "knowledge"))
    for path, code, label in stores:
        problem = _writable_store(path, code, label)
        if problem:
            findings.append(problem)
    if registry_path.is_file():
        try:
            _credentials.load(registry_path)
        except Exception as exc:
            findings.append(_finding("error", "approver-credential-missing", "approver", str(exc),
                                     "Run approver-credential init for this registry."))
        try:
            selection = _coder.show(registry_path)
            if not selection.cards:
                findings.append(_finding("error", "coder-hand-missing", "autonomy",
                                         "coder hand / owner cards are not provisioned",
                                         "Run approver-credential autonomy --mode supervised for this registry."))
        except Exception as exc:
            findings.append(_finding("error", "coder-hand-unreadable", "autonomy", str(exc),
                                     "Repair or reinitialize the approval registry."))
        # A list is the legacy, unconfigured hand; configured records have a mode/preset.
        try:
            from lazytools.projects.task_store import transaction
            with transaction(registry_path) as store:
                raw_hand = store.read(_coder._HAND_KEY)
                configured = isinstance(raw_hand, dict)
                if configured:
                    hand, live, _ = _coder.live_authority(store)
            if not configured:
                findings.append(_finding("error", "autonomy-preset-missing", "autonomy", "no autonomy preset is configured",
                                         "Run approver-credential autonomy --mode supervised --preset with-production for this registry."))
            else:
                reissue = (f"Run approver-credential autonomy --mode {hand.mode} --preset {hand.preset} "
                           "for this registry to re-issue the hand.")
                # F107: a class the preset delegates but no live owner card backs is never auto-approved,
                # so every such ticket silently waits for a human.
                unbacked = sorted(_coder.delegated_classes(hand.mode, hand.preset)
                                  - {card.action_class for card in live})
                if unbacked:
                    findings.append(_finding("warning", "autonomy-class-without-card", "autonomy",
                                             f"preset {hand.preset} ({hand.mode}) delegates {', '.join(unbacked)} "
                                             "but no live owner card backs them; their tickets will wait for a human",
                                             reissue))
                if raw_hand.get("digest") != _coder.definitions_digest():
                    findings.append(_finding("warning", "autonomy-hand-stale", "autonomy",
                                             "the coder hand was issued from older ticket classes, presets or command rules",
                                             reissue))
        except Exception as exc:
            findings.append(_finding("error", "autonomy-unreadable", "autonomy", str(exc), "Repair the approval registry."))
    # This is the same bounded/cache-backed reader used by route and dispatch.
    readings = read_readings(timeout=5.0)
    auth_finding = _claude_auth_finding(active, readings)
    if auth_finding is not None:
        findings.append(auth_finding)
    if not any(reading.error is None and reading.windows for reading in readings.values()):
        detail = "; ".join(f"{engine}: {reading.error or 'no quota windows'}"
                           for engine, reading in readings.items()) or "no telemetry returned"
        # A warning, not an error: the dispatcher already waits instead of launching when no usable
        # quota reading exists, so the run is safe; the operator should still fix it.
        findings.append(_finding("warning", "quota-telemetry-unreadable", "routing", detail,
                                 "Authenticate at least one engine and refresh its quota telemetry."))
    if getattr(args, "land", False):
        gh = shutil.which("gh")
        try:
            auth = subprocess.run([gh, "auth", "status"], text=True, capture_output=True, check=False) if gh else None
        except OSError:
            auth = None
        if auth is None or auth.returncode:
            findings.append(_finding("error", "gh-auth-missing", "landing", "GitHub CLI is not authenticated",
                                     "Install gh and run `gh auth login`, or provide GH_TOKEN."))
    held_task_ids = {task.task_id for task in active if task.data.get("start_hold")}
    return _held_task_warnings(findings, held_task_ids)


__all__ = ["Finding", "check_project"]
