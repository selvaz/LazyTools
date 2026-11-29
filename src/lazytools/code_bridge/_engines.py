"""Engine construction for the async code bridge.

Same engines, same session-registry plumbing, same confinement style as
``lazytools.connectors.code_support`` -- this module is the bridge's own
construction seam (so tests can fake it the same way
``tests/_code_fakes.py`` fakes ``_review``/``_writer``'s), not a copy of
their logic: the writer-specific configuration (which built-in tools are
granted, which sandbox, which approval gate) mirrors
``lazybridge.ext.delegation.writers.make_codex_writer`` /
``make_claude_writer``, because those are built for a *background*,
Tool-wrapped delegate inside a persistent agent (see that module's own
``_track`` docstring) and this bridge runs its engine in the *foreground*
of a one-shot CLI process instead.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:  # pragma: no cover - typing only
    from lazybridge.engines.coding import ApprovalGate
    from lazybridge.engines.sessions import SessionRegistry

    from lazytools.code_bridge._launch import Launch

#: Same ceiling ``CodeWriteTools`` uses for a real, possibly multi-file
#: change -- the SDK/App-Server default is sized for a short back-and-forth.
DEFAULT_TIMEOUT = 3600.0

#: Claude Code's SDK default of 20 agentic turns ends a real objective
#: before a single file is written; see ``_writer.py``'s own constant.
DEFAULT_CLAUDE_MAX_TURNS = 60

# Passed per invocation rather than written to ~/.claude/settings.json.  Keep
# both forms: older Claude Code releases understand includeCoAuthoredBy while
# current releases use the more precise commit/PR attribution fields.
CLAUDE_NO_ATTRIBUTION_SETTINGS: dict[str, Any] = {
    "includeCoAuthoredBy": False,
    "attribution": {"commit": "", "pr": ""},
}


def check_codex_worktree(engine: str, cwd: Path, launch: Launch) -> None:
    """Refuse linked worktrees for Codex jobs that need write access."""
    if engine != "codex" or "edit" not in launch.policy.tool_classes:
        return
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
            check=True, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return
    paths = [Path(line).resolve() for line in result.stdout.splitlines() if line]
    if len(paths) == 2 and paths[0] != paths[1]:
        # A commit needs the worktree's Git dir, common objects, the branch
        # ref and reflog, and a new .lock file next to the ref. Granting the
        # ref directory as a writable root would expose sibling refs.
        raise ValueError("Codex write jobs cannot use --cwd in a linked Git worktree. Use a full clone.")


def _report_claude_activity(on_activity: Callable[..., None], message: Any) -> None:
    """Report one SDK message, with the tool calls it starts or finishes.

    Messages are recognised by the SDK's type names, not by importing them: the
    Claude Agent SDK is an optional extra, and this runs on every engine event.
    """
    kind = type(message).__name__
    content = getattr(message, "content", None)
    blocks = content if isinstance(content, list) else []
    reported = False
    if kind == "AssistantMessage":
        for block in blocks:
            if type(block).__name__ == "ToolUseBlock":
                on_activity(tool_started=(block.id, block.name))
                reported = True
    elif kind == "UserMessage":
        for block in blocks:
            if type(block).__name__ == "ToolResultBlock":
                on_activity(tool_finished=block.tool_use_id)
                reported = True
    elif kind == "ResultMessage":
        on_activity(tools_settled=True)
        reported = True
    if not reported:
        on_activity()


def _claude_client(
    *, policy_release_report: Path | str | None = None, on_activity: Callable[..., None] | None = None,
) -> Any:
    """Agent SDK client which adds job-scoped no-attribution settings."""
    from lazybridge.engines.claude_code.sdk_client import AgentSdkClient

    class JobScopedSettingsClient(AgentSdkClient):
        @staticmethod
        def _report_session_id(options: Any, message: Any) -> None:
            if on_activity is not None:
                _report_claude_activity(on_activity, message)
            AgentSdkClient._report_session_id(options, message)

        @staticmethod
        def _sdk_options(options: Any) -> Any:
            sdk_options = AgentSdkClient._sdk_options(options)
            settings = json.loads(sdk_options.settings) if sdk_options.settings else {}
            settings.update(CLAUDE_NO_ATTRIBUTION_SETTINGS)
            return replace(sdk_options, settings=json.dumps(settings))

    # No custom transport: governed launches with a release report refuse one.
    return JobScopedSettingsClient(policy_release_report=policy_release_report)

def _make_codex_engine(**kwargs: Any) -> Any:
    """Build the ``CodexEngine`` for one job. Patched by tests (see ``_code_fakes.py``)."""
    from lazybridge.engines.codex import CodexEngine

    return CodexEngine(**kwargs)


def _make_claude_engine(**kwargs: Any) -> Any:
    """Build the ``ClaudeCodeEngine`` for one job. Patched by tests."""
    from lazybridge.engines.claude_code import ClaudeCodeEngine

    return ClaudeCodeEngine(**kwargs)


def claude_writer_instructions(temp_dir: str | None) -> str:
    """System instructions for the Claude writer (option B of the 17/10 approvals work).

    The approval gate matches ``Bash`` command TEXT, so file content written
    through a shell heredoc or ``echo >`` is matched as if it were commands
    (a script containing ``delete=False`` asks). Writing files with the
    Write/Edit tools avoids that and is already allowed. Hiding heredoc bodies
    from the gate instead was tried and removed: it could hide executed
    commands (see ``_approvals.BridgeGate``).
    """
    lines = [
        "File-writing rules for this job (they keep approval prompts for real decisions only):",
        "- Create and change files ONLY with the Write and Edit tools. Never write file content through"
        " the shell: no heredocs (cat > f <<EOF), no echo/printf redirection, no python -c that writes files.",
        "- Use Bash to run programs (tests, linters, git, your own helper scripts), not to author files.",
    ]
    if temp_dir:
        lines.append(
            f"- Put temporary helper files (scratch scripts, notes, outputs) under {temp_dir}, creating them"
            " with Write. That directory is yours for this job and is removed when it ends; do not leave"
            " helpers in the repository."
        )
    else:
        lines.append(
            "- No dedicated temp directory is available for this job: avoid temporary helper files in the"
            " repository where you can, and list any you create in your final answer."
        )
    return "\n".join(lines)


def build_codex_engine(
    *,
    cwd: str,
    gate: ApprovalGate,
    model: str | None,
    effort: str | None,
    thread_id: str | None,
    session_alias: str | None,
    session_registry: SessionRegistry,
    launch: Launch,
    state_dir: Path,
    timeout: float = DEFAULT_TIMEOUT,
    temp_dir: str | None = None,
    on_activity: Callable[[], None] | None = None,
) -> Any:
    """A ``CodexEngine`` for one foreground job: workspace-write, on-request escalations gated.

    Live web search is set explicitly rather than inherited from the user's
    ``~/.codex/config.toml``, so a job can research what it is building
    whatever that file says.

    ``temp_dir`` -- the job's own temp directory (``_tempdir``), already
    vetted -- is an extra writable root. Sandbox NETWORK access is deliberately
    left off: with no network inside the sandbox, every ``git push`` and ``gh``
    write has to escalate, and the
    escalation is what the approval gate sees. (Live web search is Codex's
    own tool, not shell network access.)"""
    from lazybridge.engines.codex.app_server import CodexAppServerClient
    from lazybridge.engines.coding import CodingAgentConfig

    class JobClient(CodexAppServerClient):
        def _spawn_command(self, config_overrides: tuple[str, ...] = ()) -> tuple[str, ...]:
            if launch.report is None and not shell:
                config_overrides = (*config_overrides, "features.shell_tool=false")
            return super()._spawn_command(config_overrides)

        async def run(self, *, progress: dict[str, Any] | None = None, **kwargs: Any) -> Any:
            if on_activity is None or progress is None:
                return await super().run(progress=progress, **kwargs)
            # The same transport activity also drives the engine's idle timeout.
            engine_activity = progress.get("on_activity")

            def report_activity() -> None:
                if engine_activity is not None:
                    engine_activity()
                on_activity()

            progress["on_activity"] = report_activity
            try:
                return await super().run(progress=progress, **kwargs)
            finally:
                if engine_activity is None:
                    progress.pop("on_activity", None)
                else:
                    progress["on_activity"] = engine_activity

    native = launch.compiled["config_overrides"]
    shell = "shell" in launch.policy.tool_classes
    writable = "edit" in launch.policy.tool_classes
    writable_roots: tuple[str, ...] | None = ()
    if writable:
        writable_roots = (temp_dir,) if temp_dir else None
    config = CodingAgentConfig.writer(gate)
    config = replace(config, codex=replace(
        config.codex, sandbox=native["sandbox_mode"], approval_policy="on-request" if shell else "never",
        web_search=native["web_search"], writable_roots=writable_roots,
        preapprove_dynamic_tools=launch.mode == "ungoverned-legacy" and launch.policy.profile == "read",
    ))
    client: CodexAppServerClient
    if launch.report is not None:
        from lazytools.code_bridge._task import MCP_CODEX_ID_ENV, MCP_CODEX_KEY_ENV, MCP_POLICY_DIGEST_ENV

        scoped = os.environ.get(MCP_POLICY_DIGEST_ENV)
        credential_id = os.environ.get(MCP_CODEX_ID_ENV) if scoped else None
        client = JobClient(
            policy_release_report=launch.report, policy_state_dir=state_dir,
            policy_api_key=os.environ.get(MCP_CODEX_KEY_ENV) if scoped else None,
            policy_credential_id=UUID(credential_id) if credential_id else None,
        )
    else:
        client = JobClient()
    return _make_codex_engine(
        model=model,
        cwd=cwd,
        reasoning_effort=effort,
        request_timeout=timeout,
        stream_idle_timeout=max(timeout * 2 / 3, 30.0),
        max_retries=0,
        thread_id=thread_id,
        persist_thread=True,
        session_alias=session_alias,
        session_registry=session_registry,
        config=config,
        client=client,
    )


def build_claude_engine(
    *,
    cwd: str,
    gate: ApprovalGate,
    model: str | None,
    effort: str | None,
    session_id: str | None,
    session_alias: str | None,
    session_registry: SessionRegistry,
    launch: Launch,
    timeout: float = DEFAULT_TIMEOUT,
    temp_dir: str | None = None,
    on_activity: Callable[..., None] | None = None,
) -> Any:
    """A ``ClaudeCodeEngine`` for one foreground job: Write/Edit/Bash, every call gated.

    ``temp_dir`` (the job's own, vetted temp directory) becomes a second file
    root, so helper files can be created there with Write as the
    instructions ask (:func:`claude_writer_instructions`)."""
    from lazybridge.engines.coding import ClaudeCodePolicy, CodingAgentConfig

    permissions = launch.compiled["settings"]["permissions"]
    extra = [name for name in permissions["allow"] if name in {"Write", "Edit"}]
    denied = set(permissions["deny"])
    if launch.mode == "ungoverned-legacy" and "shell" in launch.policy.tool_classes:
        extra.append("Bash")
        denied.remove("Bash")
    writable = "edit" in launch.policy.tool_classes
    config = CodingAgentConfig(
        claude=ClaudeCodePolicy(
            permission_mode="default",
            preapprove_application_tools=launch.mode == "ungoverned-legacy" and launch.policy.profile == "read",
            extra_tools=tuple(extra),
            disallowed_tools=tuple(sorted(denied)),
        ),
        approval_gate=gate,
    )
    kwargs: dict[str, Any] = {}
    if model:
        kwargs["model"] = model
    # Never inherit attribution behaviour from the operator's global Claude
    # settings. The client injects both legacy and current keys into this
    # job's SDK options, including policy-release jobs.
    kwargs["client"] = _claude_client(policy_release_report=launch.report, on_activity=on_activity)
    return _make_claude_engine(
        **kwargs,
        reasoning_effort=effort,
        cwd=cwd,
        file_roots=[cwd, temp_dir] if writable and temp_dir else [cwd],
        system=claude_writer_instructions(temp_dir) if extra and "Bash" in extra else None,
        web="web" in launch.policy.tools,
        max_turns=DEFAULT_CLAUDE_MAX_TURNS,
        session_id=session_id,
        session_alias=session_alias,
        session_registry=session_registry,
        persist_session=True,
        request_timeout=timeout,
        stream_idle_timeout=max(timeout * 2 / 3, 30.0),
        max_retries=0,
        config=config,
    )


def resolve_cwd(cwd: str, root: str | None) -> Path:
    """Resolve ``cwd`` against the confinement ``root`` and refuse to leave it.

    Reuses ``lazytools.connectors.code_support``'s own confinement helpers
    (same ``LAZYTOOLS_CODE_ROOT`` convention) rather than a second copy of
    the same escape check.
    """
    from lazytools.connectors.code_support._claude_review import _build_root
    from lazytools.connectors.code_support._review import _resolve_repo

    base = _build_root(root)
    return _resolve_repo(cwd, base)


__all__ = [
    "DEFAULT_CLAUDE_MAX_TURNS",
    "DEFAULT_TIMEOUT",
    "CLAUDE_NO_ATTRIBUTION_SETTINGS",
    "build_claude_engine",
    "build_codex_engine",
    "check_codex_worktree",
    "claude_writer_instructions",
    "resolve_cwd",
]
