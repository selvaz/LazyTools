"""Cloud dispatch: hand a brief to a CLOUD coding agent instead of a local engine.

A local job runs Codex or Claude Code on the owner's machine, where it
competes with production jobs during production windows. A cloud job runs on
the provider's infrastructure: this module only submits the brief, records the
returned task handle, and later polls / fetches / applies the result. Nothing
heavy runs locally, and no local process stays alive for the job.

Providers
---------
Each cloud engine is a :class:`CloudProvider`. Codex Cloud
(:class:`CodexCloud`) drives the official ``codex cloud`` CLI. Claude Code
cloud sessions (``_cloud_claude.ClaudeCloud``) use a routine's fire endpoint;
Claude has no status API, so its status and result
come from the ``claude/...`` branch the session pushes. See
``docs/code-bridge.md`` ("Cloud jobs") and ``docs/code-bridge-cloud-setup.md``.

Configuration (``~/.lazytools/code-bridge.toml``, same file as ``[concurrency]``)::

    [cloud]
    concurrency = 4          # live cloud jobs at once, all providers; 0 = unlimited
    default_where = "local"  # what `run` does without --where: local | cloud | auto
    unmapped = "error"        # optional fallback for a repo absent from [cloud.codex.envs]: local | error
    busy_windows = []        # e.g. ["21:00-01:30"]: local time ranges where `auto` sends jobs to the cloud
    min_submit_interval = 2  # seconds between two submits to the same provider; 0 = no spacing
    submit_retries = 2       # extra attempts after a submit that errors at once (backoff); 0 = none

    [cloud.codex]
    concurrency = 2          # optional per-provider limit, in addition to the global one

    [cloud.codex.envs]
    "selvaz/LazyTools" = "env_0123abcd"   # git remote 'owner/name' -> Codex Cloud env id

    [cloud.claude]
    concurrency = 2
    default_routine = "nightly" # unattended Claude jobs must use a routine

    [cloud.claude.models]    # tier -> model for Claude cloud sessions (default: claude-sonnet-5-5)
    critical = "claude-opus-5-5"

    [cloud.claude.routines.nightly]       # optional: fire a claude.ai routine instead of `claude --cloud`
    id = "trig_0123"
    token_env = "LAZYTOOLS_ROUTINE_NIGHTLY_TOKEN"   # the env var NAME; tokens never go in this file
    repo = "selvaz/LazyTools"             # must match the routine's settings
    branch = "main"

Concurrency
-----------
Cloud jobs never take a local engine slot (``_concurrency.EngineSlot``): they
use no local CPU, so they must not block -- or be blocked by -- a local Codex
job. They have their own limit, counted from the job Store (records with
``where == "cloud"`` that are not terminal), refreshed against the provider
before a submit is refused, and admitted under the same machine-wide guard
lock the engine slots use, so two submits cannot both take the last place.

Data boundary
-------------
A cloud agent sees only what its environment clones from the git remote. It
cannot read local files, local databases, mapped drives, or anything else on
this machine -- including production data. Briefs that depend on local data
must stay local jobs.
"""

from __future__ import annotations

import json
import os
import random
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any, Protocol

from lazytools.code_bridge import _cloud_place, _cloud_preflight, _concurrency, _store
from lazytools.code_bridge._lockfile import _pid_alive
from lazytools.code_bridge._preamble import strip_writer_preamble as _strip_writer_preamble
from lazytools.code_bridge._preamble import with_writer_preamble as _with_writer_preamble

WHERE_LOCAL = "local"
WHERE_CLOUD = "cloud"
DEFAULT_CLOUD_CONCURRENCY = 4
#: Minimum seconds between two cloud submits to the same provider (all
#: processes on this machine). Submits fired within a second of each other were
#: rejected by the provider; spacing them lets each one through.
DEFAULT_MIN_SUBMIT_INTERVAL = 2.0
#: Extra attempts after a submit that fails straight away.
DEFAULT_SUBMIT_RETRIES = 2
#: A failed submit is retried only if it failed this fast (seconds): a provider
#: rejecting a burst answers at once, while a slow failure may have created a task.
SUBMIT_RETRY_WINDOW = 15.0
SUBMIT_RETRY_BASE_DELAY = 2.0
SUBMIT_CLOCK_PREFIX = "code-bridge:cloud-submit-clock:"
#: Model a Claude cloud session runs when neither ``--model``, a mapped tier nor
#: ``[cloud.claude.models] default`` names one. Codex Cloud has no such setting:
#: the CLI ignores ``-c model`` for cloud tasks, so the environment's default applies.
DEFAULT_CLAUDE_CLOUD_MODEL = "claude-sonnet-5-5"
CLOUD_REPORT_PATH = ".bridge/report.md"
BRIDGE_ARTIFACT_PREFIX = ".bridge/"
APPLY_OWNER_FILE = "lazytools-apply-owner"
MIN_WORKTREE_Z_GIT = (2, 36)
CLOUD_REPORT_SUFFIX = (
    "\n\nBefore finishing, write your final report to `.bridge/report.md` in the repository root (Markdown). "
    "Always write it, even if you change nothing else."
)
CLOUD_TIERS = ("basic", "writing", "thinking", "critical")
SETUP_DOC = "docs/code-bridge-cloud-setup.md"
_MODEL_RE = re.compile(r"[A-Za-z0-9_.:/\[\]-]{1,100}")
#: Seconds any single ``codex cloud`` call may take. Submitting and polling
#: are short network round-trips; ``apply`` downloads and applies one diff.
CLI_TIMEOUT = 300.0
_ERROR_LOG_RETENTION_SECONDS = 7 * 24 * 60 * 60
_MOVED_ERROR_LOG = re.compile(r"[a-z]+-error-\d+-\d+\.log")
#: Non-terminal statuses a cloud job record can hold. "submitting" holds a
#: place in the cloud limit while ``codex cloud exec`` is still running.
ACTIVE_STATUSES = ("submitting", "running")
TERMINAL_STATUSES = ("done", "partial", "failed", "interrupted")
#: A cloud job id becomes a file and directory name (``cloud-worktrees/<id>``),
#: so only lowercase hex (8-32 digits, what ``uuid4().hex`` produces) or a
#: canonical UUID is accepted -- never anything that could be a path.
JOB_ID_RE = re.compile(r"[0-9a-f]{8,32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
#: ``wait`` on a cloud job never runs unbounded: without ``--timeout`` it
#: gives up after this many seconds (exit 3).
DEFAULT_CLOUD_WAIT_TIMEOUT = 2 * 3600.0
MAX_POLL_BACKOFF = 60.0
PROVIDER_RETRY_BASE_DELAY = 1.0
POLL_CLOCK_PREFIX = "code-bridge:cloud-poll-clock:"
_RETRY_AFTER_RE = re.compile(r"(?i)retry-after(?:\s+header)?\s*[:=]?\s*(\d+(?:\.\d+)?)")
_TRANSIENT_TRANSPORT_RE = re.compile(
    r"(?im)^\s*(?:(?:cloud task[ \t]+)?(?:http[ \t]+)?error:[ \t]*)*get_task_details failed:[ \t]*[^\r\n]*"
    r"(?:\b(?:HTTP(?:/\d(?:\.\d)?)?[ \t]+)?(?:429|5\d\d)\b|\b(?:timed?[ \t]+out|timeout)\b)"
)
_PROVIDER_TIMEOUT_RE = re.compile(
    r"(?i)\b(?:timed[ \t]+out|(?:request|connection|operation|gateway)[ \t]+timeout)\b"
)
_TRANSIENT_PROVIDER_RE = re.compile(
    r"(?i)(?:\bHTTP(?:/\d(?:\.\d)?)?[ \t]+(?:429|5\d\d)\b"
    r"|\bstatus(?:[ \t]+code)?[ \t:=]+(?:429|5\d\d)\b"
    r"|\b429[ \t]+too[ \t]+many[ \t]+requests\b"
    r"|\b(?:timed[ \t]+out|(?:request|connection|operation|gateway)[ \t]+timeout)\b)"
)
_ENV_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_ROUTINE_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_ROUTINE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ENV_VAR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
#: Keys allowed under ``[cloud.<provider>]``.
_PROVIDER_KEYS: dict[str, frozenset[str]] = {
    "codex": frozenset({"envs", "concurrency"}),
    "claude": frozenset({"routines", "concurrency", "models", "default_routine"}),
}

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\b(sk|rk|pk|ghp|gho|ghs|ghu|github_pat|xox[abpr])[-_][A-Za-z0-9_-]{10,}"),
    re.compile(r"(?i)\b(token|api[_-]?key|secret|password|authorization)(\s*[:=]\s*)(\S+)"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),  # JWT
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),  # AWS access key id
    re.compile(r"\b(?:glpat|npm|AIza)[-_A-Za-z0-9]{16,}"),  # GitLab / npm / Google API keys
)


def redact(text: str) -> str:
    """Mask credential-looking substrings before provider output is stored or printed."""
    for pattern in _SECRET_PATTERNS:
        if pattern.groups == 3:
            text = pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", text)
        else:
            text = pattern.sub("[redacted]", text)
    return text


def _is_transient_transport_error(text: str) -> bool:
    """Match the CLI's polling-error line, not status titles or messages."""
    return _TRANSIENT_TRANSPORT_RE.search(text) is not None


def _retry_transient_provider_call(call: Any, *, retry_timeouts: bool = True) -> Any:
    """Retry a diff/apply provider call with backoff inside its existing call timeout."""
    deadline = time.monotonic() + CLI_TIMEOUT
    delay = PROVIDER_RETRY_BASE_DELAY
    last_error: BaseException | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if last_error is not None:
                raise last_error
            raise CloudError("cloud provider call timed out")
        try:
            return call(remaining)
        except (CloudError, OSError, subprocess.TimeoutExpired) as exc:
            if not _TRANSIENT_PROVIDER_RE.search(str(exc)):
                raise
            if not retry_timeouts and (
                isinstance(exc, subprocess.TimeoutExpired) or _PROVIDER_TIMEOUT_RE.search(str(exc))
            ):
                raise CloudError(
                    "cloud apply timed out and was not retried because it may have partially changed the worktree"
                ) from exc
            last_error = exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(MAX_POLL_BACKOFF, delay * 2)


def redact_obj(value: Any) -> Any:
    """:func:`redact` every string inside ``value`` (dicts, lists, tuples), keys included.

    For JSON output: redacting the serialised text instead could cut through
    a closing quote and leave invalid JSON.
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {redact_obj(key): redact_obj(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_obj(item) for item in value]
    return value


def _inside(path: Path, container: Path) -> bool:
    """``path`` resolves to ``container`` itself or somewhere below it."""
    return path.resolve().is_relative_to(container.resolve())

CREATE_ENV_HINT = (
    "create a single-repo Codex Cloud environment for {repo} (https://chatgpt.com/codex/settings/environments), "
    'then map it in {path}:\n\n    [cloud.codex.envs]\n    "{repo}" = "<env id>"\n\nSee docs/code-bridge-cloud-setup.md '
    "for the full walk-through (`lazytools-code-bridge cloud-envs` lists what is configured)."
)


class CloudError(RuntimeError):
    """A cloud operation failed; the message is meant for the operator as-is.

    Every message is passed through :func:`redact` when the error is built,
    so provider output quoted in one (a submit that printed no task id, a
    failed ``codex cloud`` call) never carries a credential to a terminal,
    a log or the job record.
    """

    def __init__(self, *args: object) -> None:
        super().__init__(*(redact(arg) if isinstance(arg, str) else arg for arg in args))


class CloudEnvUnmapped(CloudError):
    """A Codex Cloud repository has no configured environment."""

    def __init__(self, repo: str, path: Any) -> None:
        self.repo = repo
        super().__init__(
            f'no Codex Cloud environment is mapped for {repo}; add '
            f'[cloud.codex.envs] "{repo}" = "<env id>" in {path}. '
            'Alternatively, use --where local or set [cloud] unmapped = "local".'
        )

    def payload(self) -> dict[str, Any]:
        return {"ok": False, "error_code": "cloud_env_unmapped", "repo": self.repo, "error": str(self)}


class CloudNotImplemented(CloudError):
    """The provider is a documented extension point, not an implementation."""


class CloudBusy(CloudError):
    def __init__(self, limit: int, holders: list[dict[str, Any]], provider: str | None = None) -> None:
        self.limit = limit
        self.holders = holders
        self.provider = provider
        jobs = ", ".join(str(h.get("job_id", "?"))[:8] for h in holders) or "unknown"
        scope = f"{provider} cloud jobs" if provider else "cloud jobs"
        knob = f"[cloud.{provider}] concurrency" if provider else "[cloud] concurrency"
        super().__init__(
            f"{scope} are at their concurrency limit ({limit}): {jobs} still active. "
            f"Wait for one (`lazytools-code-bridge wait <job>`), or change {knob} in "
            f"{_concurrency.config_path()}."
        )


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CloudConfig:
    concurrency: int | None = DEFAULT_CLOUD_CONCURRENCY
    #: provider -> {"owner/name": env id}
    envs: dict[str, dict[str, str]] = field(default_factory=dict)
    #: routine name -> {id, token_env, repo, branch}; repo/branch mirror the routine settings
    routines: dict[str, dict[str, str]] = field(default_factory=dict)
    #: routine used by unattended Claude submissions when --routine is omitted
    default_routine: str | None = None
    path: Path | None = None
    #: what ``run`` does without ``--where``: "local", "cloud" or "auto"
    default_where: str = "local"
    #: what ``auto`` does when Codex has no environment mapping for this repository
    unmapped: str = "error"
    #: local-time ranges ("21:00-01:30") in which ``auto`` prefers the cloud
    busy_windows: tuple[str, ...] = ()
    #: provider -> its own live-job limit (None = unlimited), on top of ``concurrency``
    provider_concurrency: dict[str, int | None] = field(default_factory=dict)
    #: provider -> {tier or "default": model}
    models: dict[str, dict[str, str]] = field(default_factory=dict)
    #: seconds between two submits to one provider (0 = no spacing)
    min_submit_interval: float = DEFAULT_MIN_SUBMIT_INTERVAL
    #: extra attempts after a submit that errors immediately (0 = none)
    submit_retries: int = DEFAULT_SUBMIT_RETRIES


def load_config(path: Path | None = None) -> CloudConfig:
    """The ``[cloud]`` table of the bridge config; defaults when absent."""
    path = path or _concurrency.config_path()
    if not path.is_file():
        return CloudConfig(path=path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path}: not valid TOML: {exc}") from exc
    _concurrency.validate_top_level(data, path)
    table = data.get("cloud", {})
    if not isinstance(table, dict):
        raise ValueError(f"{path}: [cloud] must be a table")
    concurrency: int | None = DEFAULT_CLOUD_CONCURRENCY
    envs: dict[str, dict[str, str]] = {}
    routines: dict[str, dict[str, str]] = {}
    default_routine: str | None = None
    default_where = "local"
    unmapped = "error"
    windows: tuple[str, ...] = ()
    provider_limits: dict[str, int | None] = {}
    models: dict[str, dict[str, str]] = {}
    min_interval = DEFAULT_MIN_SUBMIT_INTERVAL
    retries = DEFAULT_SUBMIT_RETRIES
    for key, value in table.items():
        if key == "min_submit_interval":
            if type(value) not in (int, float) or value < 0:
                raise ValueError(f"{path}: [cloud] min_submit_interval must be a number of seconds >= 0 "
                                 f"(0 = no spacing), got {value!r}")
            min_interval = float(value)
        elif key == "submit_retries":
            if type(value) is not int or value < 0:
                raise ValueError(f"{path}: [cloud] submit_retries must be an integer >= 0, got {value!r}")
            retries = value
        elif key == "concurrency":
            if type(value) is not int or value < 0:
                raise ValueError(f"{path}: [cloud] concurrency must be an integer >= 0 (0 = unlimited), got {value!r}")
            concurrency = value or None
        elif key == "default_where":
            if value not in _cloud_place.WHERE_CHOICES:
                raise ValueError(f"{path}: [cloud] default_where must be one of "
                                 f"{', '.join(_cloud_place.WHERE_CHOICES)}, got {value!r}")
            default_where = value
        elif key == "unmapped":
            if value not in ("local", "error"):
                raise ValueError(f'{path}: [cloud] unmapped must be "local" or "error", got {value!r}')
            unmapped = value
        elif key == "busy_windows":
            if not isinstance(value, list) or not all(isinstance(w, str) for w in value):
                raise ValueError(f'{path}: [cloud] busy_windows must be a list of "HH:MM-HH:MM" strings')
            try:
                for window in value:
                    _cloud_place.parse_window(window)
            except ValueError as exc:
                raise ValueError(f"{path}: [cloud] {exc}") from exc
            windows = tuple(value)
        elif key in PROVIDERS:
            if not isinstance(value, dict):
                raise ValueError(f"{path}: [cloud.{key}] must be a table")
            unknown = value.keys() - _PROVIDER_KEYS[key]
            if key == "codex" and "models" in unknown:
                raise ValueError(
                    f"{path}: [cloud.codex.models] is not supported: the Codex CLI ignores `-c model` for cloud "
                    "tasks, so a Codex Cloud task always runs the model its environment is set to (change it in "
                    "the environment's settings at chatgpt.com/codex)"
                )
            if key == "claude" and "envs" in unknown:
                raise ValueError(
                    f"{path}: [cloud.claude.envs] is not supported: `claude --cloud` has no environment flag; "
                    "choose the default cloud environment at claude.ai/code (see docs/code-bridge-cloud-setup.md)"
                )
            if unknown:
                raise ValueError(f"{path}: [cloud.{key}] has unknown keys: {sorted(unknown)}")
            if "concurrency" in value:
                limit = value["concurrency"]
                if type(limit) is not int or limit < 0:
                    raise ValueError(f"{path}: [cloud.{key}] concurrency must be an integer >= 0 (0 = unlimited), "
                                     f"got {limit!r}")
                provider_limits[key] = limit or None
            if key == "claude":
                routines = _load_routines(value.get("routines", {}), path)
                configured_default = value.get("default_routine")
                if configured_default is not None:
                    if not isinstance(configured_default, str) or not _ROUTINE_NAME_RE.fullmatch(configured_default):
                        raise ValueError(f"{path}: [cloud.claude] default_routine must be a valid routine name")
                    if configured_default not in routines:
                        raise ValueError(
                            f"{path}: [cloud.claude] default_routine {configured_default!r} is not configured "
                            "under [cloud.claude.routines]"
                        )
                    default_routine = configured_default
                models["claude"] = _load_models(value.get("models", {}), path)
                continue
            mapping = value.get("envs", {})
            if not isinstance(mapping, dict):
                raise ValueError(f"{path}: [cloud.{key}.envs] must be a table of \"owner/name\" = \"env id\"")
            for repo, env_id in mapping.items():
                if not re.fullmatch(r"[^/\s]+/[^/\s]+", repo):
                    raise ValueError(f"{path}: [cloud.{key}.envs] key {repo!r} is not 'owner/name'")
                if not isinstance(env_id, str) or not env_id.strip():
                    raise ValueError(f"{path}: [cloud.{key}.envs] {repo!r} must map to a non-empty env id string")
            envs[key] = {repo.lower(): env_id.strip() for repo, env_id in mapping.items()}
        else:
            raise ValueError(
                f"{path}: [cloud] names unknown key {key!r} (one of concurrency, default_where, unmapped, busy_windows, "
                f"min_submit_interval, submit_retries, "
                f"{', '.join(sorted(PROVIDERS))})"
            )
    return CloudConfig(concurrency=concurrency, envs=envs, routines=routines, default_routine=default_routine,
                       path=path, default_where=default_where, unmapped=unmapped,
                       busy_windows=windows, provider_concurrency=provider_limits, models=models,
                       min_submit_interval=min_interval, submit_retries=retries)


def _load_models(table: Any, path: Path) -> dict[str, str]:
    """Validate ``[cloud.claude.models]``: tier (or ``default``) -> model id."""
    if not isinstance(table, dict):
        raise ValueError(f"{path}: [cloud.claude.models] must be a table of tier = \"model id\"")
    for tier, model in table.items():
        if tier != "default" and tier not in CLOUD_TIERS:
            raise ValueError(f"{path}: [cloud.claude.models] key {tier!r} is not a tier "
                             f"({', '.join(CLOUD_TIERS)}) or 'default'")
        if not isinstance(model, str) or not _MODEL_RE.fullmatch(model.strip()):
            raise ValueError(f"{path}: [cloud.claude.models] {tier!r} must map to a model id string")
    return {tier: model.strip() for tier, model in table.items()}


def model_for(engine: str, config: CloudConfig, *, tier: str | None = None, explicit: str | None = None,
              routine: str | None = None) -> tuple[str | None, str | None]:
    """``(model to request, note)`` for a cloud job.

    Claude cloud: ``--model``, else the tier's ``[cloud.claude.models]`` entry,
    else its ``default`` entry, else :data:`DEFAULT_CLAUDE_CLOUD_MODEL`. A
    routine fixes its own model. Codex Cloud always uses its environment's
    default (the CLI ignores ``-c model`` for cloud), so an explicit model is
    refused rather than silently dropped.
    """
    if engine == "codex":
        if explicit:
            raise CloudError("Codex Cloud ignores model overrides (the CLI ignores `-c model` for cloud tasks); the "
                             "environment's own default model applies. Drop --model, or use --engine claude")
        return None, "Codex Cloud uses the environment's default model" if tier else None
    if routine is not None:
        declared = config.routines.get(routine, {}).get("model")
        if explicit and explicit != declared:
            if declared:
                raise CloudError(f"--model {explicit!r} does not match routine {routine!r}, which declares model "
                                 f"{declared!r}: drop --model, or omit --routine to pick the routine by model")
            raise CloudError("--model cannot override a routine's model: declare `model = ...` on the routine "
                             "entry and omit --routine, or change the model in the routine's settings")
        if declared:
            return declared, f"the routine's declared model ({declared})"
        return None, "the routine's own model applies"
    table = config.models.get("claude", {})
    return (explicit or (tier and table.get(tier)) or table.get("default") or DEFAULT_CLAUDE_CLOUD_MODEL), None


def _load_routines(table: Any, path: Path) -> dict[str, dict[str, str]]:
    """Validate Claude routines, including the repository and branch they run against."""
    if not isinstance(table, dict):
        raise ValueError(
            f"{path}: [cloud.claude.routines] must be a table of name = {{ id, token_env, repo, branch }}"
        )
    routines: dict[str, dict[str, str]] = {}
    for name, entry in table.items():
        where = f"{path}: [cloud.claude.routines.{name}]"
        if not _ROUTINE_NAME_RE.fullmatch(name):
            raise ValueError(f"{where}: routine names may use letters, digits, '_', '.', '-' only")
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be a table with id and token_env")
        if "token" in entry or "bearer" in entry:
            raise ValueError(
                f"{where}: never store the token in the config; put it in an environment variable and set "
                "token_env to that variable's NAME"
            )
        unknown = entry.keys() - {"id", "token_env", "repo", "branch", "model"}
        if unknown:
            raise ValueError(
                f"{where} has unknown keys: {sorted(unknown)} (only id, token_env, repo, branch, model)"
            )
        routine_id, token_env, repo, branch = (
            entry.get("id"), entry.get("token_env"), entry.get("repo"), entry.get("branch")
        )
        if not isinstance(routine_id, str) or not _ROUTINE_ID_RE.fullmatch(routine_id):
            raise ValueError(f"{where}: id must be the routine id (letters, digits, '_', '-'), e.g. \"trig_...\"")
        if not isinstance(token_env, str) or not _ENV_VAR_RE.fullmatch(token_env):
            raise ValueError(f"{where}: token_env must be an environment variable NAME, e.g. LAZYTOOLS_ROUTINE_TOKEN")
        if not isinstance(repo, str) or not re.fullmatch(r"[^/\s]+/[^/\s]+", repo):
            raise ValueError(f"{where}: repo must match the routine's GitHub repository as 'owner/name'")
        if (not isinstance(branch, str) or branch.startswith("-")
                or subprocess.run(["git", "check-ref-format", "--branch", branch], capture_output=True).returncode):
            raise ValueError(f"{where}: branch must match the routine's valid git branch name")
        routines[name] = {"id": routine_id, "token_env": token_env, "repo": repo.lower(), "branch": branch}
        if "model" in entry:
            model = entry["model"]
            if not isinstance(model, str) or not _MODEL_RE.fullmatch(model.strip()):
                raise ValueError(f"{where}: model must be the model id the routine runs, e.g. \"claude-haiku-5-5\"")
            routines[name]["model"] = model.strip()
    return routines


def routines_by_model(config: CloudConfig, model: str) -> list[str]:
    """Names of the configured routines whose declared ``model`` is ``model``."""
    return sorted(name for name, entry in config.routines.items() if entry.get("model") == model)


def select_routine(config: CloudConfig, *, routine: str | None, model: str | None) -> str | None:
    """The routine a Claude cloud job fires.

    ``--routine`` wins. Otherwise ``--model M`` picks the single routine that
    declares ``model = "M"``; zero or several matches are refused with the
    configured routines and their models. With neither, ``default_routine``.
    """
    if routine is not None or not model:
        return routine or config.default_routine
    matches = routines_by_model(config, model)
    if len(matches) == 1:
        return matches[0]
    known = ", ".join(f"{name} ({entry.get('model', 'no model declared')})"
                      for name, entry in sorted(config.routines.items())) or "none configured"
    problem = "no routine declares" if not matches else f"several routines declare ({', '.join(matches)})"
    raise CloudError(
        f"--model {model!r}: {problem} that model in [cloud.claude.routines.<name>] of {config.path}. "
        f"Configured routines: {known}. Add one routine per model with `model = \"{model}\"`, "
        "or pass --routine <name> to choose among several. See docs/code-bridge-cloud-setup.md"
    )


# --------------------------------------------------------------------------- #
# git helpers
# --------------------------------------------------------------------------- #


class CheckoutMissingError(CloudError):
    """The job's checkout is no longer available."""


def _check_branch_name(root: Path, branch: str) -> None:
    if not root.is_dir():
        raise CheckoutMissingError(f"checkout folder missing: {root}")
    result = subprocess.run(
        ["git", "check-ref-format", "--branch", branch], capture_output=True, text=True
    ) if not branch.startswith("-") else None
    if result is None or result.returncode or result.stdout.strip() != branch:
        raise CloudError(f"{branch!r} is not a valid branch name")


def _git(cwd: Path, *args: str, check: bool = True, timeout: float = 60, input_text: str | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, input=input_text,
    )
    if check and proc.returncode != 0:
        raise CloudError(f"git {' '.join(args)} failed in {cwd}: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def repo_root(cwd: Path) -> Path:
    if not cwd.is_dir():
        raise CheckoutMissingError(f"checkout folder missing: {cwd}")
    return Path(_git(cwd, "rev-parse", "--show-toplevel"))


def parse_remote(url: str) -> str | None:
    """``owner/name`` from an https, ssh or scp-style git remote URL."""
    from urllib.parse import urlsplit

    url = url.strip()
    if "://" in url:
        try:
            parsed = urlsplit(url)
            if not parsed.hostname:
                return None
            url = parsed.path
        except ValueError:
            return None
    else:
        url = url.rsplit("@", 1)[-1]
    match = re.search(r"[:/]([^/:\s]+)/([^/\s]+?)(?:\.git)?/?$", url)
    if not match:
        return None
    return f"{match.group(1)}/{match.group(2)}"


def repo_slug(cwd: Path, remote: str = "origin") -> str:
    url = _git(cwd, "remote", "get-url", remote, check=False)
    if not url:
        raise CloudError(f"{cwd} has no '{remote}' git remote: a cloud agent can only work on a pushed repository")
    slug = parse_remote(url)
    if slug is None:
        raise CloudError(f"cannot read 'owner/name' from the '{remote}' remote URL")
    return slug


def current_branch(cwd: Path) -> str:
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    if not branch or branch == "HEAD":
        raise CloudError(f"{cwd} is on a detached HEAD: pass --branch to say which remote branch the cloud agent starts from")
    return branch


def _probe_branch(root: Path) -> str:
    """Use the remote default branch, falling back to the checked-out branch."""
    prefix = "refs/remotes/origin/"
    tracking_head = _git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False)
    if tracking_head.startswith(prefix):
        return tracking_head.removeprefix(prefix)
    remote_head = _git(root, "ls-remote", "--symref", "origin", "HEAD", check=False)
    for line in remote_head.splitlines():
        if match := re.fullmatch(r"ref: refs/heads/(.+)\tHEAD", line):
            return match.group(1)
    return current_branch(root)


# --------------------------------------------------------------------------- #
# status and diff parsing
# --------------------------------------------------------------------------- #

#: Provider wording -> bridge status. Checked in order; first hit wins, so
#: failure words come before the ones that also appear in progress text.
_STATUS_WORDS: tuple[tuple[str, str], ...] = (
    ("cancel", "interrupted"),
    ("error", "failed"),
    ("fail", "failed"),
    ("ready", "done"),
    ("complete", "done"),
    ("succeed", "done"),
    ("success", "done"),
    ("applied", "done"),
    ("pending", "running"),
    ("queued", "running"),
    ("running", "running"),
    ("in progress", "running"),
    ("in_progress", "running"),
    ("working", "running"),
)


def _map_status(word: str) -> str | None:
    word = word.strip().lower()
    for needle, status in _STATUS_WORDS:
        if needle in word:
            return status
    return None


@dataclass(frozen=True)
class CloudStatus:
    status: str  # one of "running", "done", "failed", "interrupted"
    raw_status: str
    message: str
    raw: str
    #: provider-specific fields merged into the job record (e.g. Claude's result branch)
    extra: dict[str, Any] = field(default_factory=dict)


def parse_status(text: str) -> CloudStatus:
    """Read a ``codex cloud status`` output into a bridge status.

    The CLI's output format is not a documented contract, so this is
    deliberately tolerant: a JSON object with a ``status`` field; else a
    ``status: <word>`` line (any case, optional brackets); else a known
    status word on the first line only. Everything that is not the status
    line is kept as the message. Unrecognised output counts as still running
    -- a poll must never declare a job finished on text it does not
    understand -- and the raw text is kept for the operator.
    """
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            raw_status = str(payload.get("status") or payload.get("state") or "")
            message = str(
                payload.get("message") or payload.get("final_message") or payload.get("summary") or ""
            )
            return CloudStatus(_map_status(raw_status) or "running", raw_status, message, text)
    lines = stripped.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"\s*\[?\s*(?:task\s+)?(?:status|state)\s*[:=]\s*\[?([^\]\n]+)", line, flags=re.IGNORECASE)
        if match:
            raw_status = match.group(1).strip()
            message = "\n".join(lines[:index] + lines[index + 1 :]).strip()
            return CloudStatus(_map_status(raw_status) or "running", raw_status, message, text)
    # No explicit status field: only the FIRST line may carry the status word.
    # Scanning every line would let a message such as "fixed the error path"
    # mark a running task failed.
    # And only its leading token -- "[READY] Fix error handling" is ready, not
    # failed: the rest of the line is a task title, free text like any message.
    if lines:
        head = re.match(r"\s*\[([^\]]+)\]|\s*([A-Za-z_]+(?:\s+progress)?)", lines[0])
        token = (head.group(1) or head.group(2)) if head else ""
        mapped = _map_status(token) if token else None
        if mapped is not None:
            return CloudStatus(mapped, token.strip(), "\n".join(lines[1:]).strip(), text)
    return CloudStatus("running", "", stripped, text)


@dataclass(frozen=True)
class DiffSummary:
    files: list[str]
    added: int
    removed: int

    def text(self) -> str:
        if not self.files:
            return "diff: no changes"
        head = f"diff: {len(self.files)} file(s) changed, +{self.added} -{self.removed}"
        return "\n".join([head, *(f"  {name}" for name in self.files)])


def summarize_diff(diff: str) -> DiffSummary:
    files: list[str] = []
    added = removed = 0
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            match = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            if match:
                source, destination = match.groups()
                files.append(source)
                if destination != source:
                    files.append(destination)
            else:
                files.append(line[len("diff --git ") :])
        elif line.startswith("+++ ") or line.startswith("--- "):
            continue
        elif line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return DiffSummary(files, added, removed)


_TASK_URL = re.compile(r"https?://\S+/tasks?/([A-Za-z0-9_\-]+)")
_TASK_ID = re.compile(r"\b(task_[A-Za-z0-9_\-]+)\b")


def parse_submit(text: str) -> tuple[str, str | None]:
    """``(task id, task url or None)`` from ``codex cloud exec`` output."""
    url_match = _TASK_URL.search(text)
    if url_match:
        url = url_match.group(0).rstrip(".,;)")
        return url_match.group(1).rstrip(".,;)"), url
    id_match = _TASK_ID.search(text)
    if id_match:
        return id_match.group(1), None
    raise CloudError(f"codex cloud exec did not print a task URL or id; output was:\n{text.strip()[:2000]}")


def dispatch_label(task_id: str, attempt: int, job_id: str) -> str:
    return f"[LazyTools dispatch {task_id} attempt {attempt} job {job_id}]"


# --------------------------------------------------------------------------- #
# providers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Submission:
    handle: str  # what status/diff/apply take
    url: str | None
    env_id: str
    raw: str
    #: provider-specific fields stored on the job record at submit
    extra: dict[str, Any] = field(default_factory=dict)


class CloudProvider(Protocol):
    """What the bridge needs from one cloud engine.

    ``handle`` is whatever :meth:`submit` returned and the job record stores
    as ``cloud_handle``; every later call takes it back verbatim.
    """

    name: str

    def env_for(self, repo: str, config: CloudConfig, routine: str | None = None) -> str: ...

    def submit(self, *, repo_dir: Path, env_id: str, branch: str, prompt: str, **context: Any) -> Submission: ...

    def status(self, handle: str) -> CloudStatus: ...

    def diff(self, handle: str, *, timeout: float = CLI_TIMEOUT) -> str: ...

    def apply(self, handle: str, *, worktree: Path, timeout: float = CLI_TIMEOUT) -> str: ...


def _codex_argv() -> list[str]:
    """The command prefix that runs the Codex CLI with NO shell in between.

    On Windows a ``.cmd``/``.bat`` shim (what ``npm install -g`` creates) is
    run through ``cmd.exe``, which re-parses every argument -- a brief or a
    branch name containing ``&`` or ``|`` would become shell syntax. So a shim
    is never executed: the npm package's own ``bin/codex.js`` beside it is run
    with ``node`` directly, and a shim without one is refused.
    """
    from lazytools.connectors.code_support._codex import resolve_codex_bin

    found = resolve_codex_bin()
    if not found:
        raise CloudError("Codex CLI not found: install it, or set CODEX_BIN to its path")
    if Path(found).suffix.lower() not in (".cmd", ".bat"):
        return [found]
    shim_dir = Path(found).parent
    script = shim_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    node = shim_dir / "node.exe"
    node_path = str(node) if node.is_file() else shutil.which("node")
    if script.is_file() and node_path:
        return [node_path, str(script)]
    raise CloudError(
        f"Codex CLI resolves to the batch shim {found}, which would pass the brief through cmd.exe; "
        "set CODEX_BIN to codex.exe (or the package's bin/codex.js is missing next to the shim)"
    )


def _error_log_state(log: Path) -> tuple[int, int] | None:
    """Return size and modification time, or None if there is no regular log."""
    try:
        info = log.lstat()
    except FileNotFoundError:
        return None
    return (info.st_size, info.st_mtime_ns) if stat.S_ISREG(info.st_mode) else None


class CodexCloud:
    """Codex Cloud through the official CLI (``codex cloud exec|status|diff|apply``)."""

    name = "codex"

    @staticmethod
    def _cli_dir() -> Path:
        """Return a bridge-owned cwd so Codex cannot write logs into a checkout."""
        path = _concurrency.config_path().parent / "results" / "codex-cloud"
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CloudError(f"could not create the Codex Cloud CLI directory {path}: {exc}") from exc
        return path

    @staticmethod
    def _move_error_log(log: Path, before: tuple[int, int] | None, cli_dir: Path, verb: str) -> None:
        # Only remove a log if this invocation created or changed it.
        try:
            after = _error_log_state(log)
        except OSError:
            return
        if after is None or after == before:
            return
        try:
            log.replace(cli_dir / f"{verb}-error-{os.getpid()}-{time.time_ns()}.log")
        except OSError:
            # Replace can fail across volumes or while a log is locked.
            with suppress(OSError):
                log.unlink(missing_ok=True)
            return
        cutoff = time.time() - _ERROR_LOG_RETENTION_SECONDS
        with suppress(OSError):
            for old in cli_dir.glob("*-error-*.log"):
                with suppress(OSError):
                    if _MOVED_ERROR_LOG.fullmatch(old.name) and old.stat().st_mtime < cutoff:
                        old.unlink(missing_ok=True)

    def env_for(self, repo: str, config: CloudConfig, routine: str | None = None) -> str:
        if routine is not None:
            raise CloudError("--routine is only for --engine claude (claude.ai routines)")
        env_id = config.envs.get(self.name, {}).get(repo.lower())
        if not env_id:
            path = config.path or _concurrency.config_path()
            raise CloudEnvUnmapped(repo, path)
        return env_id

    def _run(self, *args: str, cwd: Path | None = None, allow_failure: bool = False,
             input: str | None = None, timeout: float | None = None) -> tuple[int, str, str]:
        argv = [*_codex_argv(), "cloud", *args]
        cli_dir = self._cli_dir()
        cwd = cwd or cli_dir
        log = cwd / "error.log"
        try:
            before = _error_log_state(log)
        except OSError as exc:
            raise CloudError(f"could not inspect the Codex Cloud error log in {cwd}: {exc}") from exc
        timeout = CLI_TIMEOUT if timeout is None else timeout
        try:
            proc = subprocess.run(
                argv,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                input=input,
                stdin=None if input is not None else subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise CloudError(f"codex cloud {args[0]} timed out after {timeout:g}s") from exc
        except OSError as exc:
            raise CloudError(f"could not start the Codex CLI: {exc}") from exc
        finally:
            self._move_error_log(log, before, cli_dir, args[0])
        if proc.returncode != 0 and not allow_failure:
            detail = redact((proc.stderr or proc.stdout or "").strip())
            raise CloudError(f"codex cloud {args[0]} exited {proc.returncode}: {detail[:2000]}")
        return proc.returncode, proc.stdout, proc.stderr

    def submit(self, *, repo_dir: Path, env_id: str, branch: str, prompt: str, **_context: Any) -> Submission:
        # The brief goes on stdin, never on the command line: Windows caps a
        # command line at ~32K characters and long briefs are normal.
        # `codex cloud exec` without a QUERY argument reads it from stdin.
        _, out, _ = self._run("exec", "--env", env_id, "--branch", branch, cwd=repo_dir, input=prompt)
        handle, url = parse_submit(out)
        return Submission(handle=url or handle, url=url, env_id=env_id, raw=redact(out))

    def find_submission(self, job: dict[str, Any], label: str) -> str | None:
        """Look for the dispatch label in the provider's recorded user prompt."""
        from lazytools.code_bridge import _cloud_stop

        matches: set[str] = set()
        seen: set[str] = set()
        legacy = not str(job.get("objective", "")).endswith(label)
        created_at = float(job.get("created_at") or 0)
        credentials = None
        try:
            for row in _cloud_stop.codex_tasks(env_id=job.get("env_id"), require_complete=True):
                if isinstance(updated_at := row.get("updated_at"), str):
                    try:
                        updated = datetime.fromisoformat(updated_at).timestamp()
                    except ValueError:
                        pass  # a task with no usable timestamp still needs its details checked
                    else:
                        if updated + CLI_TIMEOUT < created_at:
                            continue  # predates submission, allowing for clock skew
                handle = str(row.get("id") or row.get("task_id") or "")
                if not _TASK_ID.fullmatch(handle):
                    raise CloudError("Codex task list returned a task without an id")
                if handle in seen:
                    continue
                seen.add(handle)
                if credentials is None:
                    credentials = _cloud_stop._credentials("codex")
                token, account_id = credentials
                details = _cloud_stop._request("GET", _cloud_stop.CODEX_API.format(task_id=handle), token,
                                               account_id=account_id)
                try:
                    items = details["current_user_turn"]["input_items"]
                    prompts = [part["text"] for item in items if item.get("role") == "user"
                               for part in item["content"] if part.get("content_type") == "text"]
                except (KeyError, TypeError, AttributeError):
                    raise CloudError("Codex task details did not include the user prompt") from None
                for prompt in prompts:
                    if label in prompt.splitlines():
                        matches.add(handle)
                    elif legacy and (body := _strip_writer_preamble(prompt)).startswith(CLOUD_PREAMBLE) and (
                            body.endswith(CLOUD_REPORT_SUFFIX)):
                        # Jobs stored before the writer preamble carry only CLOUD_PREAMBLE.
                        brief = body.removeprefix(CLOUD_PREAMBLE).removesuffix(CLOUD_REPORT_SUFFIX)
                        if _store.brief_hash(brief) != job.get("brief_hash"):
                            continue
                        # Older submissions only have a brief hash. Check when the matching task was created.
                        try:
                            created = float(details["task"]["created_at"])
                            if created >= created_at:
                                matches.add(handle)
                        except (KeyError, TypeError, ValueError):
                            raise CloudError("Cannot date a Codex task matching the original dispatch brief") from None
        except (_cloud_stop.StopError, OSError, subprocess.TimeoutExpired) as exc:
            raise CloudError(redact(str(exc))) from None
        if len(matches) > 1:
            raise CloudError("Multiple Codex tasks match the dispatch")
        return next(iter(matches), None)

    def status(self, handle: str) -> CloudStatus:
        """Poll once. A non-zero exit is NOT automatically a poll error.

        ``codex cloud status`` reports a task that ended in error with a
        non-zero exit, and still prints its status. So the output is parsed
        whatever the exit code: a recognised status wins. A non-zero exit
        whose output names no status is a real poll failure (CLI, network,
        auth) and raises :class:`CloudError`.
        """
        code, out, err = self._run("status", handle, allow_failure=True)
        parsed_outputs: list[CloudStatus] = []
        safe_outputs = [redact(out), redact(err)]
        for safe_text in safe_outputs:
            parsed = parse_status(safe_text)
            parsed_outputs.append(parsed)
            # Provider truth takes precedence even when its title/message
            # happens to mention an HTTP code or timeout.  A bare leading
            # ``Error:`` in the CLI's get_task_details failure line is the
            # exception: it is an error label, not a task status token.
            # Only a leading Error label is ambiguous.  Once the provider has
            # supplied another recognised status (for example READY), text in
            # its title or message cannot turn that status into a poll error.
            transport_line = (
                parsed.raw_status.casefold() == "error" and _is_transient_transport_error(safe_text)
            )
            if (parsed.raw_status and parsed.status in ("done", "failed", "interrupted")
                    and not transport_line):
                return parsed
        for safe_text, parsed in zip(safe_outputs, parsed_outputs, strict=True):
            # The CLI can print transport failures as a status-looking line,
            # e.g. ``Error: get_task_details failed: HTTP 429 ...``.  Since
            # ``Error`` is otherwise a legitimate terminal task status, only
            # the CLI error-line shape is treated as transport failure.
            ambiguous_error = not parsed.raw_status or parsed.raw_status.casefold() == "error"
            if ambiguous_error and _is_transient_transport_error(safe_text):
                raise CloudError(safe_text.strip()[:2000])
        for parsed in parsed_outputs:
            if parsed.raw_status:
                return parsed
        if code != 0:
            detail = redact((err or out or "").strip())
            raise CloudError(f"codex cloud status exited {code}: {detail[:2000]}")
        return parse_status(redact(out))

    def diff(self, handle: str, *, timeout: float = CLI_TIMEOUT) -> str:
        return self._run("diff", handle, timeout=timeout)[1]

    def apply(self, handle: str, *, worktree: Path, timeout: float = CLI_TIMEOUT) -> str:
        return redact(self._run("apply", handle, cwd=worktree, timeout=timeout)[1])


def _claude_provider() -> CloudProvider:
    from lazytools.code_bridge._cloud_claude import ClaudeCloud

    return ClaudeCloud()


PROVIDERS: dict[str, Any] = {"codex": CodexCloud, "claude": _claude_provider}


def provider(engine: str) -> CloudProvider:
    try:
        return PROVIDERS[engine]()
    except KeyError:
        raise CloudError(f"no cloud provider for engine {engine!r} (one of {', '.join(PROVIDERS)})") from None


# --------------------------------------------------------------------------- #
# jobs
# --------------------------------------------------------------------------- #

#: Prepended to every cloud brief: the agent must not assume it can reach
#: anything the local bridge could.
CLOUD_PREAMBLE = (
    "You are running as a cloud coding agent dispatched by lazytools-code-bridge. "
    "You only have the repository as cloned from its git remote: no local files, databases or "
    "production data of the operator's machine are reachable. Do not push to the default branch; "
    "leave your changes as this task's diff.\n\n"
)


def cloud_prompt(brief: str, *, writer: bool = True) -> str:
    """The full prompt sent to a cloud agent: the one place it is composed.

    Writer jobs get the shared "ask the minimum" preamble in front; reviews
    and probes do not.
    """
    prompt = CLOUD_PREAMBLE + brief + CLOUD_REPORT_SUFFIX
    return _with_writer_preamble(prompt) if writer else prompt


def is_cloud(job: dict[str, Any] | None) -> bool:
    return job is not None and job.get("where") == WHERE_CLOUD


def _write(store: Any, registry: Any, job_id: str, meta: dict[str, Any], *, status: str,
           result: str | None = None, error: str | None = None) -> None:
    meta = {**meta, "updated_at": time.time()}
    _store.mark_completion(meta, status)
    _store.write_meta(store, job_id, meta)
    registry.write(
        job_id,
        meta.get("objective", ""),
        tool_name=meta["engine"],
        status=status,
        result=result,
        error=error,
        engine=meta["engine"],
        extra={"where": WHERE_CLOUD, "cloud_handle": meta.get("cloud_handle")},
    )


def _write_unless_terminal(store: Any, registry: Any, job_id: str, updates: dict[str, Any], *, status: str,
                           result: str | None = None, error: str | None = None) -> bool:
    """Persist a status change only if the stored record is not already terminal.

    Polls and submits talk to the provider OUTSIDE any lock, so by the time
    their answer arrives another process may have cancelled the job (or a
    concurrent poll may have finished it). Re-reading under the machine-wide
    guard and refusing to overwrite a terminal record keeps a stale answer
    from resurrecting a cancelled job (and its concurrency place). The
    ``updates`` (handle, poll metadata) are merged into the latest meta, so
    nothing another writer stored is lost. Returns whether the status was written.
    """
    with _concurrency._guard(_concurrency.load_config().slot_dir):
        current = registry.find(job_id) or {}
        meta = _store.read_meta(store, job_id) or {}
        if updates.get("last_poll_error") and not meta.get("last_poll_error") and "last_polled_at" in meta:
            meta.setdefault("last_successful_poll_at", meta["last_polled_at"])
        meta.update(updates)
        if current.get("status") in TERMINAL_STATUSES:
            # Keep the terminal status/result/error; only the metadata moves.
            _write(store, registry, job_id, meta, status=str(current["status"]),
                   result=current.get("result"), error=current.get("error"))
            return False
        _write(store, registry, job_id, meta, status=status, result=result, error=error)
        return True


def mark_interrupted(store: Any, registry: Any, job_id: str, error: str) -> bool:
    """Record a cloud job interrupted (operator cancel), unless it already ended."""
    return _write_unless_terminal(store, registry, job_id, {}, status="interrupted", error=error)


def reconcile_submission(store: Any, registry: Any, job: dict[str, Any], label: str) -> dict[str, Any]:
    """Recover a handle or close the bridge record after a conclusive lookup."""
    handle = None
    if not job.get("cloud_submission_absent"):
        pid = job.get("submit_pid")
        if isinstance(pid, int) and _pid_alive(pid):
            return job
        prov = provider(str(job["engine"]))
        lookup = getattr(prov, "find_submission", None)
        if lookup is None:
            raise CloudError(f"{job['engine']} cloud does not expose a submission lookup")
        handle = lookup(job, label)
    job_id = str(job["job_id"])
    with _concurrency._guard(_concurrency.load_config().slot_dir):
        current = _merged(store, registry, job_id)
        if current.get("status") != "submitting" or current.get("cloud_handle"):
            return current
        meta = _store.read_meta(store, job_id) or {}
        if handle:
            _write(store, registry, job_id, {**meta, "cloud_handle": handle, "submitted_at": time.time()},
                   status="running")
        else:
            _write(store, registry, job_id, {**meta, "cloud_submission_absent": True},
                   status="interrupted", error="provider has no matching dispatch")
        return _merged(store, registry, job_id)


def active_jobs(store: Any, engine: str | None = None) -> list[dict[str, Any]]:
    """Live cloud jobs (``engine``: only that provider's)."""
    rows = []
    for job in _store.all_job_records(store):
        if job.get("where") == WHERE_CLOUD and job.get("status") in ACTIVE_STATUSES:
            meta = _store.read_meta(store, str(job.get("job_id", ""))) or {}
            merged = {**meta, **job}
            if engine is None or merged.get("engine") == engine:
                rows.append(merged)
    return rows


def refresh(store: Any, registry: Any, job: dict[str, Any]) -> dict[str, Any]:
    """Poll the provider once and persist the job's new status; return the merged record.

    A terminal record is returned unchanged. A record still "submitting"
    (no handle yet) is returned unchanged too. A failed poll -- the CLI
    erred without naming a status, or its output names no status at all --
    is recorded as ``last_poll_error`` and the job stays running. Transport
    failures are observations about the poll, not task states, and therefore
    can never make a cloud job terminal.
    """
    if job.get("status") in TERMINAL_STATUSES or not job.get("cloud_handle"):
        return job
    job_id = str(job["job_id"])
    poll_error: str | None = None
    try:
        prov = provider(str(job.get("engine")))
        job_status = getattr(prov, "job_status", None)
        if job_status is not None:
            # No status API (Claude): the provider reads the job's result from git.
            state = job_status(job, claimed=_claimed_result_branches(store, job_id, job.get("repo")))
        else:
            state = prov.status(str(job["cloud_handle"]))
    except (CloudError, OSError, subprocess.TimeoutExpired) as exc:
        poll_error = redact(str(exc))
    else:
        if not state.raw_status:
            poll_error = "cloud status printed no recognisable status: " + redact(state.raw.strip())[:500]
    polled_at = time.time()
    if poll_error is not None:
        errors = int(job.get("poll_errors_in_a_row") or 0) + 1
        updates = {"last_poll_error": poll_error, "last_polled_at": polled_at, "poll_errors_in_a_row": errors}
        _write_unless_terminal(store, registry, job_id, updates, status=str(job.get("status") or "running"))
        return _merged(store, registry, job_id)
    updates = {
        "cloud_status": state.raw_status,
        "cloud_message": state.message,
        "last_polled_at": polled_at,
        "last_successful_poll_at": polled_at,
        "last_poll_error": None,
        "poll_errors_in_a_row": 0,
        **state.extra,
    }
    if state.status == "done":
        _write_unless_terminal(store, registry, job_id, updates, status="done",
                               result=state.message or state.raw.strip())
    elif state.status in ("failed", "interrupted"):
        _write_unless_terminal(store, registry, job_id, updates, status=state.status,
                               error=f"cloud task {state.raw_status or state.status}: {state.message or state.raw.strip()}")
    else:
        _write_unless_terminal(store, registry, job_id, updates, status="running")
    return _merged(store, registry, job_id)


def resync(store: Any, registry: Any, job: dict[str, Any]) -> dict[str, Any]:
    """Re-check a legacy poll-failed job and recover it from provider truth."""
    legacy_poll_error = _is_transient_transport_error(str(job.get("error") or ""))
    if (job.get("status") != "failed" or
            (not job.get("last_poll_error") and not legacy_poll_error) or
            not job.get("cloud_handle")):
        raise CloudError("resync requires a cloud job failed by an earlier poll error")
    job_id = str(job["job_id"])
    try:
        prov = provider(str(job.get("engine")))
        job_status = getattr(prov, "job_status", None)
        state = (job_status(job, claimed=_claimed_result_branches(store, job_id, job.get("repo")))
                 if job_status is not None else prov.status(str(job["cloud_handle"])))
        if not state.raw_status:
            raise CloudError("cloud status printed no recognisable status: " + redact(state.raw.strip())[:500])
    except (CloudError, OSError, subprocess.TimeoutExpired) as exc:
        meta = {**(_store.read_meta(store, job_id) or {}), "last_poll_error": redact(str(exc)),
                "last_polled_at": time.time(),
                "poll_errors_in_a_row": int(job.get("poll_errors_in_a_row") or 0) + 1}
        _write(store, registry, job_id, meta, status="running", error=None)
        return _merged(store, registry, job_id)
    new_status = state.status
    if new_status not in ("done", "failed", "interrupted"):
        new_status = "running"
    meta = _store.read_meta(store, job_id) or {}
    log = list(meta.get("job_log") or [])
    polled_at = time.time()
    log.append({"at": polled_at, "event": "resync", "from": "failed", "to": new_status,
                "cloud_status": state.raw_status})
    meta.update(cloud_status=state.raw_status, cloud_message=state.message, last_polled_at=polled_at,
                last_successful_poll_at=polled_at, last_poll_error=None, poll_errors_in_a_row=0,
                job_log=log, **state.extra)
    if new_status == "done":
        _write(store, registry, job_id, meta, status="done", result=state.message or state.raw.strip())
    elif new_status == "running":
        _write(store, registry, job_id, meta, status="running", error=None)
    else:
        _write(store, registry, job_id, meta, status=new_status,
               error=f"cloud task {state.raw_status or state.status}: {state.message or state.raw.strip()}")
    return _merged(store, registry, job_id)


def _claimed_result_branches(store: Any, job_id: str, repo: str | None) -> set[str]:
    """Result branches already attributed to OTHER cloud jobs on the SAME repository.

    Two Claude jobs never share one result branch; a branch name used in one
    repository does not reserve that name in another.
    """
    claimed = set()
    repo_key = (repo or "").lower()
    for job in _store.all_job_records(store):
        other = str(job.get("job_id", ""))
        if other == job_id or job.get("where") != WHERE_CLOUD:
            continue
        meta = _store.read_meta(store, other) or {}
        if str(meta.get("repo") or "").lower() != repo_key:
            continue
        branch = meta.get("result_branch")
        if branch:
            claimed.add(str(branch))
    return claimed


def _merged(store: Any, registry: Any, job_id: str) -> dict[str, Any]:
    record = registry.find(job_id) or {}
    return {**(_store.read_meta(store, job_id) or {}), **record}


def _admit(store: Any, registry: Any, config: CloudConfig, job_id: str, meta: dict[str, Any]) -> None:
    """Take a cloud place for ``job_id`` (record it "submitting"), or raise :class:`CloudBusy`.

    Raises :class:`CloudError` if ``job_id`` already has a record; that check
    is atomic with the insert (both under the guard lock).
    """
    limit = config.concurrency
    engine = str(meta.get("engine"))
    provider_limit = config.provider_concurrency.get(engine)
    if limit or provider_limit:
        # Refresh outside the guard (network calls), so tasks that finished
        # since their last poll free their place before we count.
        active = active_jobs(store)
        if (limit and len(active) >= limit) or (
            provider_limit and len([j for j in active if j.get("engine") == engine]) >= provider_limit
        ):
            for job in active:
                refresh(store, registry, job)
    slot_dir = _concurrency.load_config().slot_dir
    with _concurrency._guard(slot_dir):
        # The uniqueness check and the insert happen under ONE hold of the
        # machine-wide guard, so two submits of the same --job-id (threads or
        # processes) cannot both see "absent" and both write: exactly one wins.
        if _store.read_meta(store, job_id) is not None or registry.find(job_id) is not None:
            raise CloudError(f"job id {job_id!r} already exists -- refusing to overwrite its record")
        active = active_jobs(store)
        if limit and len(active) >= limit:
            raise CloudBusy(limit, active)
        same = [j for j in active if j.get("engine") == engine]
        if provider_limit and len(same) >= provider_limit:
            raise CloudBusy(provider_limit, same, provider=engine)
        _write(store, registry, job_id, meta, status="submitting")


def _remote_base(root: Path, branch: str) -> str | None:
    """The commit the cloud agent will start from: the remote's tip of ``branch``.

    Fetched first (best effort) so the recorded commit is the one the cloud
    environment clones, not a stale remote-tracking ref. ``None`` when the
    branch is not on the remote (or the fetch and the ref both fail).
    """
    _git(root, "fetch", "--quiet", "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}", check=False)
    sha = _git(root, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}", check=False)
    return sha or None


def _wait_for_submit_turn(store: Any, engine: str, minimum_interval: float) -> None:
    """Wait until this process may submit, then record the actual submit time.

    Submits from any process on this machine are spaced at least
    ``minimum_interval`` seconds apart, so a burst is not rejected by the provider.
    The store holds the time of the last *actual* submit. A waiter re-checks it
    after every sleep, so a process that wakes late, or several that wake
    together, cannot undercut the spacing.
    """
    if minimum_interval <= 0:
        return
    key = f"{SUBMIT_CLOCK_PREFIX}{engine}"
    while True:
        with _concurrency._guard(_concurrency.load_config().slot_dir):
            now = time.time()
            raw = store.read(key)
            previous = float(raw) if isinstance(raw, (int, float)) else 0.0
            wait = previous + minimum_interval - now
            if wait <= 0:
                store.write(key, now)
                return
        time.sleep(wait)


def _submit_with_retry(prov: Any, store: Any, config: CloudConfig, engine: str, kwargs: dict[str, Any]) -> Submission:
    """``prov.submit`` after the spacing delay; an immediate error is retried with backoff.

    Only a :class:`CloudError` that came back within :data:`SUBMIT_RETRY_WINDOW`
    seconds and is not a timeout is retried (a slow or timed-out submit may have
    created a task, and a retry would duplicate it). The final error names the
    attempt count and keeps the provider's own message.
    """
    attempts = 1 + max(0, config.submit_retries)
    for attempt in range(1, attempts + 1):
        _wait_for_submit_turn(store, engine, config.min_submit_interval)
        started = time.monotonic()
        try:
            return prov.submit(**kwargs)
        except CloudError as exc:
            quick = time.monotonic() - started <= SUBMIT_RETRY_WINDOW and "timed out" not in str(exc)
            if attempt >= attempts or not quick:
                if attempt > 1:
                    raise CloudError(f"{exc} (after {attempt} attempts)") from exc
                raise
            time.sleep(SUBMIT_RETRY_BASE_DELAY * 2 ** (attempt - 1) * random.uniform(0.75, 1.25))
    raise AssertionError("unreachable")  # pragma: no cover


def _require_remote_branch(root: Path, branch: str) -> None:
    """Fail fast when ``branch`` is not on ``origin``.

    ``git ls-remote --exit-code`` exits 2 only when the remote answered and has
    no such branch. Any other failure (offline, auth) is not proof of absence,
    so it is left to the later steps instead of blocking the submit.
    """
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    if proc.returncode == 2:
        raise CloudError(
            f"branch {branch!r} does not exist on the 'origin' remote. --branch is the base branch the cloud agent "
            "starts from: push it first (git push -u origin <branch>) or pass an existing branch"
        )


def submit_job(
    *,
    engine: str,
    cwd: Path,
    task: str | _cloud_preflight.Probe,
    branch: str | None = None,
    db_path: Path | None = None,
    job_id: str | None = None,
    config: CloudConfig | None = None,
    routine: str | None = None,
    pr: int | None = None,
    open_pr: bool = False,
    land: bool = False,
    rebase_ok: bool = False,
    model: str | None = None,
    tier: str | None = None,
    title: str | None = None,
    network: bool = False,
    extra_meta: dict[str, Any] | None = None,
    submit_guard: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Submit ``task`` to the cloud provider for ``engine``; return the job record.

    A structured ``Probe`` task supplies its own brief and skips Codex manifest
    eligibility so it can collect the evidence needed to create the manifest.
    ``pr`` works on that pull request's head branch (the job records the PR);
    ``open_pr`` records that landing should open a new branch and PR against
    ``branch``; ``land`` makes ``wait`` / ``cloud-sync`` land the result by
    themselves, refusing a moved base unless ``rebase_ok``. ``tier`` and
    ``model`` pick a Claude cloud model (:func:`model_for`). ``extra_meta`` is
    merged into the record (used by cloud reviews).

    Raises :class:`CloudError` (no job recorded) for a missing env mapping,
    a repository without a usable remote or the cloud limit; a failure of the
    submit call itself is recorded as a failed job and re-raised.
    """
    import uuid

    probe = isinstance(task, _cloud_preflight.Probe)
    if probe and (engine != "codex" or pr is not None or open_pr or land or extra_meta):
        raise CloudError("preflight probes are Codex jobs without review or landing options")
    brief = task if isinstance(task, str) else task.brief()
    if job_id is not None and not JOB_ID_RE.fullmatch(job_id):
        raise CloudError(f"job id must be 8-32 lowercase hex digits or a UUID, got {redact(job_id)[:80]!r}")
    config = config or load_config()
    if engine == "claude" and routine is None:
        routine = select_routine(config, routine=None, model=model)
        if routine is None:
            raise CloudError(
                "unattended Claude cloud jobs require a routine API trigger; create one at claude.ai/code, "
                f"configure [cloud.claude.routines.<name>] in {config.path}, then pass --routine <name> or set "
                "[cloud.claude] default_routine. See docs/code-bridge-cloud-setup.md"
            )
    if pr is not None and open_pr:
        raise CloudError("--pr and --open-pr are alternatives: work on an existing PR's branch, or open a new PR")
    if land and not (pr is not None or open_pr):
        open_pr = True  # landing needs somewhere to go: a new PR is the default
    prov = provider(engine)
    root = repo_root(cwd)
    repo = repo_slug(root)
    env_id = prov.env_for(repo, config, routine)  # first: a repo with no environment fails before anything else
    if not _ENV_ID_RE.fullmatch(env_id):
        raise CloudError(f"env id {env_id!r} for {repo} has unexpected characters")
    if engine == "codex" and not probe:
        preflight = _cloud_preflight.check(
            repo=repo, env_id=env_id, brief=brief, root=root, network=network,
        )
        if not preflight.eligible:
            print(f"warning: cloud preflight advisory: {preflight.reason}; submitting anyway", file=sys.stderr)
    chosen_model, model_note = model_for(engine, config, tier=tier, explicit=model, routine=routine)
    pr_info: dict[str, Any] = {}
    if pr is not None:
        from lazytools.code_bridge import _gh

        view = _gh.pr_view(repo, pr)
        if str(view.get("state", "")).upper() != "OPEN":
            raise CloudError(f"PR #{pr} of {repo} is {str(view.get('state', '?')).lower()}, not open")
        if view.get("isCrossRepository"):
            raise CloudError(f"PR #{pr} comes from a fork: a cloud agent cannot work on, or push to, a fork's branch")
        head_ref = str(view.get("headRefName") or "")
        if branch and branch != head_ref:
            raise CloudError(f"--branch {branch!r} conflicts with PR #{pr}, whose head branch is {head_ref!r}: "
                             "drop --branch, the PR's head is the branch the cloud agent works on")
        branch = head_ref
        pr_info = {"pr_number": int(view.get("number") or pr), "pr_url": view.get("url"), "pr_head": head_ref,
                   "pr_base": view.get("baseRefName"), "pr_head_sha_at_submit": view.get("headRefOid")}
    branch = branch or (_probe_branch(root) if probe else current_branch(root))
    _check_branch_name(root, branch)
    _require_remote_branch(root, branch)
    job_id = job_id or uuid.uuid4().hex
    store = _store.build_store(db_path)
    registry = _store.build_job_registry(store)
    if _store.read_meta(store, job_id) is not None or registry.find(job_id) is not None:
        # Fast path only (skips the fetch below); _admit re-checks atomically.
        raise CloudError(f"job id {job_id!r} already exists -- refusing to overwrite its record")
    precheck = getattr(prov, "precheck", None)
    if precheck is not None:
        precheck(repo_dir=root, branch=branch, routine=routine, config=config)
    base_commit = _remote_base(root, branch)
    meta: dict[str, Any] = {
        "job_id": job_id,
        "engine": engine,
        "where": WHERE_CLOUD,
        "cwd": str(cwd),
        "repo_root": str(root),
        "repo": repo,
        "env_id": env_id,
        "branch": branch,
        "base_commit": base_commit,
        # Stored and printed redacted; the provider still receives the brief as written.
        "objective": redact(brief),
        "brief_hash": _store.brief_hash(brief),
        "title": redact(title.strip()) if title and title.strip() else None,
        "created_at": time.time(),
        "cloud_handle": None,
        "submit_pid": os.getpid(),
        "open_pr": bool(open_pr),
        "land": bool(land),
        "rebase_ok": bool(rebase_ok),
        "tier": tier,
        "model": chosen_model,
        "model_note": model_note,
        **pr_info,
        **(extra_meta or {}),
    }
    if probe:
        meta["preflight_probe"] = True
    if engine == "claude":
        from lazytools.code_bridge._cloud_claude import ENV_NOTE, named_branch

        meta["named_result_branch"] = named_branch(brief)
        # An unnamed Claude session gets an unambiguous branch before it is
        # submitted.  This is the only branch later status/apply operations
        # will accept for this job.
        meta["claude_result_branch"] = meta["named_result_branch"] or f"claude/lazytools-{job_id}"
        if routine is None:
            meta["environment_note"] = ENV_NOTE
    _admit(store, registry, config, job_id, meta)
    try:
        _store.record_relaunch(store, job_id, brief, repo, now=float(meta["created_at"]))
    except Exception as exc:
        print(f"warning: cloud job submitted locally but its relaunch intervention could not be recorded: {exc}", file=sys.stderr)
    # Reviews and probes are not writer jobs: they do not get the "ask the minimum" preamble.
    writer = not (probe or (extra_meta or {}).get("review"))
    try:
        if submit_guard is not None:
            submit_guard()
        sub = _submit_with_retry(
            prov, store, config, engine,
            dict(repo_dir=root, env_id=env_id, branch=branch, prompt=cloud_prompt(brief, writer=writer),
                 job_id=job_id, db_path=db_path, routine=routine, config=config, model=chosen_model),
        )
    except BaseException as exc:
        _write(store, registry, job_id, meta, status="failed", error=redact(f"cloud submit failed: {exc}"))
        raise
    # Cancelled while `codex cloud exec` ran: keep "interrupted", but still
    # record the handle so the operator can find and stop the remote task.
    _write_unless_terminal(
        store, registry, job_id,
        {**sub.extra, "cloud_handle": sub.handle, "cloud_url": sub.url, "submitted_at": time.time()},
        status="running",
    )
    return _merged(store, registry, job_id)


def is_bridge_artifact(path: str) -> bool:
    """Whether ``path`` is bridge-owned job transport rather than task output."""
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized == ".bridge" or normalized.startswith(BRIDGE_ARTIFACT_PREFIX)


def report_from_diff(diff: str) -> tuple[str | None, list[str]]:
    """Return the final report and provider paths excluding all bridge artifacts."""
    report_lines: list[str] = []
    files = summarize_diff(diff).files
    current: str | None = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            match = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            current = match.group(2) if match else None
        elif current == CLOUD_REPORT_PATH and line.startswith("+") and not line.startswith("+++"):
            report_lines.append(line[1:])
    report = "\n".join(report_lines).strip() or None
    return report, [name for name in files if not is_bridge_artifact(name)]


def strip_report_diff(diff: str) -> str:
    """Remove every bridge-owned artifact's complete unified-diff section."""
    sections = re.split(r"(?=^diff --git )", diff, flags=re.MULTILINE)
    kept: list[str] = []
    for section in sections:
        header = section.splitlines()[0] if section else ""
        match = re.match(r"diff --git a/(.+?) b/(.+)$", header)
        if not match or not (is_bridge_artifact(match.group(1)) or is_bridge_artifact(match.group(2))):
            kept.append(section)
    return "".join(kept)


def clean_bridge_artifacts(worktree: Path, base: str) -> list[str]:
    """Restore every ``.bridge/`` path to ``base`` and return the skipped paths."""
    # A single revision compares the base tree with both HEAD and the worktree.
    # That covers committed Claude results as well as Codex's uncommitted apply.
    changed = _git(worktree, "diff", "--no-renames", "--name-only", "-z", base, "--", ".bridge", check=False)
    # `git diff` cannot see new, untracked files.  Codex apply commonly creates
    # the report transport file that way, so enumerate untracked paths too.
    untracked = _git(
        worktree, "ls-files", "--others", "--exclude-standard", "-z", "--", ".bridge", check=False
    )
    paths = list(dict.fromkeys(
        path for path in (changed + untracked).split("\0") if path and is_bridge_artifact(path)
    ))
    for path in paths:
        if _git(worktree, "ls-tree", "--name-only", base, "--", path, check=False):
            _git(worktree, "checkout", base, "--", path)
        else:
            target = worktree / path
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink(missing_ok=True)
            _git(worktree, "rm", "--cached", "-q", "--ignore-unmatch", "--", path, check=False)
    return paths


def _completed_task_diff(prov: Any, job: dict[str, Any]) -> str:
    """Fetch a completed task diff, normalizing only Codex's no-diff diagnostic."""
    try:
        return _retry_transient_provider_call(lambda timeout: prov.diff(str(job["cloud_handle"]), timeout=timeout))
    except CloudError as exc:
        detail = str(exc).partition(": ")[2]
        if str(job.get("status")) != "done" or not detail.startswith("No diff available for task "):
            raise
        return ""


def capture_report(store: Any, registry: Any, job: dict[str, Any], diff: str | None = None) -> tuple[dict[str, Any], str]:
    """Persist the report carried by a Codex task diff, without another fetch when supplied."""
    if diff is None:
        prov = provider(str(job["engine"]))
        job_diff = getattr(prov, "job_diff", None)
        diff = job_diff(job) if job_diff is not None else _completed_task_diff(prov, job)
    report, _files = report_from_diff(diff)
    meta = _store.read_meta(store, str(job["job_id"])) or {}
    meta["report"] = report
    _write(store, registry, str(job["job_id"]), meta, status=str(job["status"]),
           result=job.get("result"), error=job.get("error"))
    return _merged(store, registry, str(job["job_id"])), diff


def result_text(job: dict[str, Any], *, diff: str | None = None) -> str:
    """Final message plus a summary of the task's diff (fetched live)."""
    parts = [f"[{job.get('status')}] cloud job {job.get('job_id')} ({job.get('engine')}, {job.get('cloud_url') or job.get('cloud_handle')})"]
    message = job.get("result") or job.get("cloud_message") or job.get("error") or ""
    if message:
        parts.append(str(message).strip())
    if job.get("status") == "done":
        parts.append("report:\n" + (str(job.get("report")).strip() if job.get("report") else "(none provided)"))
    if job.get("cloud_handle"):
        try:
            if diff is None:
                prov = provider(str(job["engine"]))
                job_diff = getattr(prov, "job_diff", None)
                diff = job_diff(job) if job_diff is not None else prov.diff(str(job["cloud_handle"]))
            if job.get("result_branch"):
                parts.append(f"result branch: {job['result_branch']} (fetched from origin)")
            parts.append(summarize_diff(strip_report_diff(diff)).text())
        except CloudError as exc:
            parts.append(f"diff: unavailable ({exc})")
    if job.get("pushed_sha"):
        parts.append(f"pushed: {job.get('landed_branch')} @ {str(job['pushed_sha'])[:12]}")
    if job.get("pr_url"):
        parts.append(f"pr: {job['pr_url']}")
    if job.get("land_error") and not job.get("landed_at"):
        parts.append(f"landing: not done ({job['land_error']})")
    if job.get("review_comment_url"):
        parts.append(f"review comment: {job['review_comment_url']} (verdict {job.get('review_verdict')})")
    elif job.get("review_note"):
        parts.append(f"review comment: not posted ({job['review_note']})")
    elif job.get("review_posted_at"):
        parts.append(f"review comment: posted (verdict {job.get('review_verdict')})")
    return redact("\n".join(parts))


def worktrees_dir(db_path: Path | None = None) -> Path:
    return (db_path or _store.default_db_path()).parent / "cloud-worktrees"


def apply_job(
    store: Any,
    registry: Any,
    job: dict[str, Any],
    *,
    db_path: Path | None = None,
    branch: str | None = None,
    worktree: Path | None = None,
    rebase: bool = False,
    source: str | None = None,
    rebase_flag: str = "--rebase",
) -> dict[str, Any]:
    """Apply a finished cloud task in a NEW git worktree on a NEW branch.

    Never touches the operator's checkout: ``git worktree add -b`` creates
    both, starting from the commit the task started from (``base_commit``,
    recorded at submit). If the target branch's head has moved since, the
    apply is refused unless ``rebase`` is set, in which case the worktree
    starts at the new head instead. Nothing is pushed -- pushing stays a
    separate, approved step.
    """
    if not job.get("cloud_handle"):
        raise CloudError(f"job {job.get('job_id')} has no cloud task to apply")
    if job.get("status") != "done":
        raise CloudError(f"job {job.get('job_id')} is {job.get('status')}, not done: only a finished task can be applied")
    if job.get("applied_worktree"):
        raise CloudError(f"job {job['job_id']} was already applied in {job['applied_worktree']}")
    job_id = str(job["job_id"])
    if not JOB_ID_RE.fullmatch(job_id):
        raise CloudError(f"job id {redact(job_id)[:80]!r} is not hex or a UUID; refusing to derive paths from it")
    root = Path(str(job.get("repo_root") or repo_root(Path(str(job["cwd"])))))
    branch = branch or f"cloud/{job_id[:8]}"
    _check_branch_name(root, branch)
    managed_worktree = worktree is None
    if worktree is None:
        container = worktrees_dir(db_path).expanduser().resolve()
        worktree = (container / job_id).resolve()
        if not _inside(worktree, container) or worktree == container:
            raise CloudError(f"{worktree} is outside {container}")
    else:
        worktree = worktree.expanduser().resolve()
    prov = provider(str(job["engine"]))
    if hasattr(prov, "apply_job"):
        if worktree.exists():
            if managed_worktree:
                # Intentionally compared with job.base_commit: a branch left at the claude
                # result tip is refused safely, with the manual removal command.
                _remove_clean_unmarked_worktree(
                    root, worktree, branch, job_id, str(job.get("base_commit") or "")
                )
            if worktree.exists():
                raise CloudError(f"{worktree} already exists: remove it or pass --worktree")
        return _apply_from_branch(
            store, registry, prov, job, root=root, worktree=worktree, branch=branch, source=source
        )
    if source is not None:
        raise CloudError("--source is only for Claude cloud jobs (their result is a claude/ branch)")
    base_branch = str(job.get("branch") or "HEAD")
    base_commit = str(job.get("base_commit") or "")
    if not base_commit:
        # No unchecked fallback onto whatever origin/<branch> or the local
        # branch is now: without the recorded base there is no way to tell
        # whether the agent ever saw that tree.
        raise CloudError(
            f"job {job_id} has no recorded base commit (fetching origin/{base_branch} failed when it was "
            "submitted, or the branch was not on the remote), so there is no way to check that the diff applies "
            "to the tree the agent saw; refusing to apply. Re-submit it from a pushed branch, or inspect it with "
            "`lazytools-code-bridge result`"
        )
    head = _remote_base(root, base_branch)
    rebased_from = None
    if head and head != base_commit:
        if not rebase:
            raise CloudError(
                f"origin/{base_branch} has moved from {base_commit[:12]} (the task's base) to {head[:12]} since the "
                f"task was submitted; refusing to apply onto a branch the agent never saw. Pass {rebase_flag} to apply "
                "onto the new head (the diff may not apply cleanly)"
            )
        base, rebased_from = head, base_commit
    elif _git(root, "rev-parse", "--verify", "--quiet", f"{base_commit}^{{commit}}", check=False):
        base = base_commit  # the exact commit the cloud task started from
    else:
        raise CloudError(
            f"the task's base commit {base_commit[:12]} is not in {root} and origin/{base_branch} could not be "
            "fetched; refusing to apply onto an unchecked base. Fetch the branch and retry"
        )
    # Fetch the authoritative path list before creating anything.  Besides
    # avoiding a half-created checkout when this fails, it lets a retry
    # distinguish remnants of this job from unrelated operator work.
    diff_files = _completed_task_diff(prov, job)
    job, diff_files = capture_report(store, registry, job, diff_files)
    _report, applied_files = report_from_diff(diff_files)
    skipped_artifacts = [name for name in summarize_diff(diff_files).files if is_bridge_artifact(name)]
    branch_checkout = not bool(job.get("pr_number"))
    _reconcile_apply_remnants(
        store, root, worktree, branch, base, set(applied_files), job_id=job_id,
        branch_checkout=branch_checkout, allow_unmarked=managed_worktree,
    )
    worktree.parent.mkdir(parents=True, exist_ok=True)
    # A PR head branch may already be checked out in another worktree.  PR
    # application does not need to own that branch: landing publishes the
    # resulting detached HEAD explicitly to the recorded PR branch.
    if branch_checkout:
        _git(root, "worktree", "add", "-b", branch, str(worktree), base)
    else:
        _git(root, "worktree", "add", "--detach", str(worktree), base)
    try:
        _record_apply_owner(worktree, job_id)
        # The provider's diff is the authority for what landing may stage.  In
        # particular, the Codex CLI may create its own untracked files while
        # applying a task; those are not part of the task result.
        output = (_retry_transient_provider_call(
            lambda timeout: prov.apply(str(job["cloud_handle"]), worktree=worktree, timeout=timeout),
            retry_timeouts=False,
        ) if applied_files else "")
        cleaned_artifacts = clean_bridge_artifacts(worktree, base)
        skipped_artifacts = list(dict.fromkeys([*skipped_artifacts, *cleaned_artifacts]))
        report_dir = worktree / ".bridge"
        if report_dir.is_dir() and not any(report_dir.iterdir()):
            report_dir.rmdir()
    except BaseException as exc:
        _after_failed_apply(store, registry, root, job_id, worktree, branch if branch_checkout else None, exc)
        raise
    status_lines = _git(worktree, "status", "--porcelain", check=False)
    meta = _store.read_meta(store, job_id) or {}
    meta.update(applied_worktree=str(worktree), applied_branch=branch, applied_base=base,
                applied_files=applied_files, skipped_bridge_artifacts=skipped_artifacts, applied_at=time.time())
    _write(store, registry, job_id, meta, status=str(job["status"]), result=job.get("result"), error=job.get("error"))
    return {
        "job_id": job_id,
        "worktree": str(worktree),
        "branch": branch,
        "base": base,
        "changed": [line for line in status_lines.splitlines() if line.strip()],
        "output": output.strip(),
        "pushed": False,
        "rebased_from": rebased_from,
        "base_branch": base_branch,
    }


def _record_apply_owner(worktree: Path, job_id: str) -> None:
    # Git removes this private directory with the worktree. A new checkout at
    # the same path cannot inherit ownership from a stale job record.
    git_dir = Path(_git(worktree, "rev-parse", "--absolute-git-dir"))
    try:
        (git_dir / APPLY_OWNER_FILE).write_text(job_id, encoding="ascii")
    except OSError as exc:
        raise CloudError(f"could not record ownership of apply worktree {worktree}: {exc}") from exc


def _apply_owner(worktree: Path) -> str | None:
    git_dir = _git(worktree, "rev-parse", "--absolute-git-dir", check=False)
    if git_dir:
        with suppress(OSError, UnicodeError):
            return (Path(git_dir) / APPLY_OWNER_FILE).read_text(encoding="ascii")
    return None


def _git_at_command(directory: Path, command: str) -> str:
    path = directory.as_posix()
    quoted = "'" + path.replace("'", "''") + "'" if os.name == "nt" else shlex.quote(path)
    return f"git -C {quoted} {command}"


@cache
def _git_version() -> str:
    """Return the Git version once per bridge process."""
    return _git(Path.cwd(), "--version")


def _worktree_records(root: Path) -> list[tuple[Path, list[str]]]:
    version_text = _git_version()
    match = re.search(r"\bgit version (\d+)\.(\d+)", version_text, re.IGNORECASE)
    if not match or tuple(map(int, match.groups())) < MIN_WORKTREE_Z_GIT:
        found = version_text.removeprefix("git version ").strip() or "unknown"
        raise CloudError(
            f"Git 2.36 or newer is required for safe worktree inspection; found {found}"
        )
    records = _git(root, "worktree", "list", "--porcelain", "-z").split("\0\0")
    worktrees = []
    for record in records:
        location, *fields = record.split("\0")
        if location.startswith("worktree "):
            worktrees.append((Path(location.removeprefix("worktree ")).resolve(), fields))
    return worktrees


def _recorded_branch_holders(store: Any, root: Path, worktree: Path, branch_ref: str,
                             records: list[tuple[Path, list[str]]]) -> list[Path]:
    """Find checkouts to detach and refuse any holder without ownership evidence."""
    branch = branch_ref.removeprefix("refs/heads/")
    holders: list[Path] = []
    for index, (path, fields) in enumerate(records):
        if f"branch {branch_ref}" not in fields:
            continue
        if any(field.partition(" ")[0] == "prunable" for field in fields):
            raise CloudError(f"branch {branch} is held by a prunable worktree at {path}. "
                             f"To release it before retrying, run {_git_at_command(root, 'worktree prune')}")
        if path == worktree:
            continue
        owner = _apply_owner(path) if index and path.is_dir() else None
        meta = (_store.read_meta(store, owner) or {}) if owner else {}
        if any(Path(meta[key]).resolve() == path for key in ("applied_worktree", "apply_failed_worktree") if meta.get(key)):
            holders.append(path)
        else:
            raise CloudError(f"branch {branch} is checked out in {path} without verified bridge ownership. "
                             f"To release it before retrying, run {_git_at_command(path, 'checkout --detach')}")
    return holders


def _reconcile_apply_remnants(store: Any, root: Path, worktree: Path, branch: str, base: str, expected: set[str], *,
                              job_id: str, branch_checkout: bool, allow_unmarked: bool = False) -> None:
    """Release recorded checkouts and remove only safe remnants of this apply."""
    branch_ref = f"refs/heads/{branch}"
    existing_worktree = worktree.exists()
    records = _worktree_records(root) if branch_checkout or existing_worktree else []
    holders = []
    branch_tip = ""
    if branch_checkout:
        holders = _recorded_branch_holders(store, root, worktree, branch_ref, records)
        branch_tip = _git(root, "rev-parse", "--verify", "--quiet", branch_ref, check=False)
    problems: list[str] = []
    if branch_tip and branch_tip != base:
        problems.append(f"branch {branch} contains commits beyond base {base[:12]}")

    if existing_worktree:
        top = _git(worktree, "rev-parse", "--show-toplevel", check=False)
        head = _git(worktree, "rev-parse", "HEAD", check=False)
        checked_out = _git(worktree, "symbolic-ref", "--quiet", "HEAD", check=False)
        if not top or Path(top).resolve() != worktree:
            problems.append(f"{worktree} is not the expected git worktree")
        if head != base:
            problems.append(f"worktree {worktree} is at {head[:12] or 'an unknown commit'}, not base {base[:12]}")
        expected_head = branch_ref if branch_checkout else ""
        if checked_out != expected_head:
            label = checked_out.removeprefix("refs/heads/") or "detached HEAD"
            problems.append(f"worktree {worktree} is on {label}, not {branch if branch_checkout else 'detached HEAD'}")
        tracked = _git(worktree, "--no-optional-locks", "diff", "--name-only", "-z", "HEAD", check=False)
        staged = _git(worktree, "--no-optional-locks", "diff", "--cached", "--name-only", "-z", "HEAD", check=False)
        untracked = _git(worktree, "ls-files", "--others", "--exclude-standard", "-z", check=False)
        ignored = _git(
            worktree, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", check=False
        )
        changed = {name for name in (tracked + staged + untracked + ignored).split("\0") if name}
        unrelated = sorted(changed - expected - {"error.log"})
        if unrelated:
            problems.append(f"worktree {worktree} has unrelated changes: {', '.join(repr(p) for p in unrelated)}")
        linked = any(path == worktree for path, _ in records[1:])
        owner = _apply_owner(worktree)
        marker_missing_after_add = allow_unmarked and linked and owner is None and not changed
        if not marker_missing_after_add and (not linked or owner != job_id):
            problems.append(f"worktree {worktree} has no verified ownership for this apply. Pass --worktree "
                            "with a new path")
            if branch_checkout and checked_out == branch_ref:
                problems.append(f"to release {branch}, run {_git_at_command(worktree, 'checkout --detach')}")

    if problems:
        raise CloudError(
            f"leftover landing branch {branch} and worktree {worktree} contain unexpected work; refusing to "
            f"discard it: {'; '.join(problems)}"
        )
    for path in holders:
        try:
            _git(path, "checkout", "--detach")
        except CloudError as exc:
            command = _git_at_command(path, "checkout --detach")
            raise CloudError(f"{exc}. To release {branch} before retrying, run {command}") from exc
    if existing_worktree:
        _git(root, "worktree", "remove", "--force", str(worktree))
    if branch_tip:
        _git(root, "branch", "-D", branch)


def _worktree_status_including_ignored(worktree: Path) -> tuple[str, list[str]]:
    """Return worktree status without allowing config or ignore rules to hide files."""
    # Forced removal also deletes ignored files, and status.showUntrackedFiles=no would hide them.
    status = _git(worktree, "status", "--porcelain", "--ignored", "--untracked-files=normal", check=False)
    ignored = [line[3:] for line in status.splitlines() if line.startswith("!! ")]
    return status, ignored


def _remove_clean_unmarked_worktree(root: Path, worktree: Path, branch: str, job_id: str, base: str) -> None:
    """Remove an unmarked remnant only when it is still at the job's base."""
    branch_ref = f"refs/heads/{branch}"
    records = _worktree_records(root)
    linked = any(path == worktree for path, _fields in records[1:])
    status, ignored = _worktree_status_including_ignored(worktree)
    clean = not status
    checked_out = _git(worktree, "symbolic-ref", "--quiet", "HEAD", check=False)
    branch_tip = _git(root, "rev-parse", "--verify", "--quiet", branch_ref, check=False)
    if base and linked and clean and checked_out == branch_ref and branch_tip == base and _apply_owner(worktree) is None:
        _git(root, "worktree", "remove", "--force", str(worktree))
        _git(root, "branch", "-D", branch, check=False)
        return
    manual = _git_at_command(root, f"worktree remove {shlex.quote(str(worktree))}")
    if branch_tip and base and branch_tip != base:
        reason = f"branch {branch} contains commits beyond base {base[:12]}; "
    elif ignored:
        reason = (f"it holds ignored files, which removal would delete (save them first): "
                  f"{', '.join(repr(name) for name in ignored)}; ")
    else:
        reason = ""
    raise CloudError(
        f"{worktree} already exists without verified ownership for job {job_id}; {reason}"
        f"refusing to discard it. To remove it manually, run {manual}"
    )


def _apply_from_branch(store: Any, registry: Any, prov: Any, job: dict[str, Any], *, root: Path,
                       worktree: Path, branch: str, source: str | None) -> dict[str, Any]:
    """Apply a job whose result is a pushed branch (Claude): check it out in a new worktree; never push."""
    job_id = str(job["job_id"])
    outcome = prov.apply_job(store, registry, job, worktree=worktree, branch=branch, source=source)
    try:
        _record_apply_owner(worktree, job_id)
    except BaseException as exc:
        _after_failed_apply(
            store, registry, root, job_id, worktree, branch, exc,
            expected_base=str(outcome.get("base") or ""), allow_unmarked=True,
        )
        raise
    meta = _store.read_meta(store, job_id) or {}
    meta.update(applied_worktree=str(worktree), applied_branch=branch, applied_base=outcome["base"],
                applied_source_branch=outcome["source_branch"], applied_at=time.time())
    _write(store, registry, job_id, meta, status=str(job["status"]), result=job.get("result"), error=job.get("error"))
    return {
        "job_id": job_id,
        "worktree": str(worktree),
        "branch": branch,
        "base": outcome["base"],
        "source_branch": outcome["source_branch"],
        "changed": [],
        "output": redact(outcome.get("output") or ""),
        "pushed": False,
        "rebased_from": None,
        "base_branch": job.get("branch"),
    }


def _after_failed_apply(store: Any, registry: Any, root: Path, job_id: str, worktree: Path, branch: str | None,
                        exc: BaseException, *, expected_base: str = "", allow_unmarked: bool = False) -> None:
    """Make a failed apply retryable without losing anything it changed.

    Untouched worktree (no changes at all): remove it and its branch, so the
    same ``apply <job>`` can simply be run again. Partial changes: keep both,
    record where they are, and say so -- they are never deleted blindly.
    """
    dirty, ignored = _worktree_status_including_ignored(worktree) if worktree.exists() else ("", [])
    owner = _apply_owner(worktree) if worktree.exists() else None
    head = _git(worktree, "rev-parse", "HEAD", check=False) if worktree.exists() else ""
    branch_ref = f"refs/heads/{branch}" if branch else ""
    checked_out = _git(worktree, "symbolic-ref", "--quiet", "HEAD", check=False) if worktree.exists() else ""
    ownership_proven = owner == job_id or (
        allow_unmarked and owner is None and bool(expected_base) and head == expected_base
        and (not branch or checked_out == branch_ref)
    )
    if not dirty and ownership_proven:
        _git(root, "worktree", "remove", "--force", str(worktree), check=False)
        if branch:
            _git(root, "branch", "-D", branch, check=False)
        return
    meta = _store.read_meta(store, job_id) or {}
    meta.update(apply_failed_worktree=str(worktree), apply_failed_branch=branch, apply_error=redact(str(exc)))
    _store.write_meta(store, job_id, meta)
    if isinstance(exc, CloudError):
        location = f"{worktree} (branch {branch})" if branch else str(worktree)
        cleanup = _git_at_command(root, f"worktree remove {shlex.quote(str(worktree))}")
        if branch:
            cleanup += f"; {_git_at_command(root, f'branch -D {shlex.quote(branch)}')}"
        ignored_note = ""
        if ignored:
            ignored_note = (
                " It holds ignored files, which removal would delete (save them first): "
                f"{', '.join(repr(name) for name in ignored)}."
            )
        exc.args = (redact(
            f"{exc} -- partial changes kept in {location}.{ignored_note} Inspect them, then run {cleanup} before retrying, "
            f"or retry with --worktree{' and --branch' if branch else ''}"),
        )


def wait_job(store_factory: Any, job_id: str, *, timeout: float | None, interval: float) -> dict[str, Any] | None:
    """Poll a cloud job until terminal or ``timeout``; return the last merged record (None if gone)."""
    deadline = None if timeout is None else time.monotonic() + timeout
    first = True
    while True:
        store = store_factory()
        registry = _store.build_job_registry(store)
        job = registry.find(job_id)
        if job is None:
            return None
        merged = _merged(store, registry, str(job["job_id"]))
        job, got_turn = poll_job_once(store, registry, merged, interval=interval, deadline=deadline,
                                      immediate=first)
        first = False
        if not got_turn:
            return job
        if job.get("status") in TERMINAL_STATUSES:
            return job
        if deadline is not None and time.monotonic() >= deadline:
            return job


def poll_job_once(
    store: Any, registry: Any, job: dict[str, Any], *, interval: float, deadline: float | None,
    immediate: bool = False, nonblocking: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Take a shared poll turn, or consume a poll completed by another waiter.

    The durable per-task reservation is shared by ``wait``, ``wait-any`` and
    reconciliation callers.  ``bool`` is false only when the caller's deadline
    expires before its reserved turn.
    """
    merged = _merged(store, registry, str(job["job_id"]))
    errors = int(merged.get("poll_errors_in_a_row") or 0)
    retry_after = _retry_after_seconds(str(merged.get("last_poll_error") or ""))
    exponent = min(63, max(0, errors - 1))
    backoff = min(MAX_POLL_BACKOFF, interval * (2 ** exponent)) if errors else interval
    delay = 0.0 if immediate and not errors and retry_after is None else max(backoff, retry_after or 0.0)
    if errors and merged.get("last_polled_at"):
        elapsed = max(0.0, time.time() - float(merged["last_polled_at"]))
        delay = max(0.0, delay - elapsed)
    # A check-once call (notably ``wait-any --timeout 0``) must still get one
    # provider observation.  Jitter is useful when a poll is actually delayed,
    # but turning an otherwise immediate first poll into a future poll makes a
    # zero/very-short deadline skip the provider altogether.
    if delay:
        delay += random.uniform(0.0, max(0.001, interval * 0.25))
    polled_at = merged.get("last_polled_at")
    got_turn = (_wait_for_poll_turn(store, str(merged["job_id"]), interval, delay, deadline,
                                    nonblocking=True) if nonblocking else
                _wait_for_poll_turn(store, str(merged["job_id"]), interval, delay, deadline))
    if not got_turn:
        return merged, False
    latest = _merged(store, registry, str(merged["job_id"]))
    if latest.get("last_polled_at") != polled_at:
        return latest, True
    return refresh(store, registry, merged), True


def _retry_after_seconds(error: str) -> float | None:
    match = _RETRY_AFTER_RE.search(error)
    return float(match.group(1)) if match else None


def _wait_for_poll_turn(
    store: Any, task_id: str, minimum_interval: float, delay: float, deadline: float | None, *,
    nonblocking: bool = False,
) -> bool:
    """Reserve and honour a store-backed per-task poll time."""
    key = f"{POLL_CLOCK_PREFIX}{task_id}"
    with _concurrency._guard(_concurrency.load_config().slot_dir):
        now = time.time()
        raw = store.read(key)
        previous = float(raw) if isinstance(raw, (int, float)) else 0.0
        poll_at = max(now + delay, previous + minimum_interval)
        wait = max(0.0, poll_at - now)
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        if ((not nonblocking and (remaining is None or wait <= remaining))
                or (nonblocking and wait == 0)):
            store.write(key, poll_at)
    if nonblocking and wait > 0:
        return False
    if remaining is not None and wait > remaining:
        if remaining:
            time.sleep(remaining)
        return False
    wait = max(0.0, poll_at - time.time())
    if wait:
        time.sleep(wait)
    return True


__all__ = [
    "ACTIVE_STATUSES",
    "DEFAULT_CLOUD_WAIT_TIMEOUT",
    "JOB_ID_RE",
    "CLOUD_PREAMBLE",
    "cloud_prompt",
    "DEFAULT_CLOUD_CONCURRENCY",
    "PROVIDERS",
    "WHERE_CLOUD",
    "WHERE_LOCAL",
    "CloudBusy",
    "CloudConfig",
    "CloudError",
    "CloudNotImplemented",
    "CloudProvider",
    "CloudStatus",
    "CodexCloud",
    "active_jobs",
    "apply_job",
    "is_cloud",
    "load_config",
    "parse_remote",
    "parse_status",
    "parse_submit",
    "provider",
    "resync",
    "redact",
    "redact_obj",
    "refresh",
    "repo_slug",
    "result_text",
    "submit_job",
    "summarize_diff",
    "wait_job",
]
