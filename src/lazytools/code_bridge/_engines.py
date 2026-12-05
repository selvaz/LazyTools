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

import asyncio
import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from lazytools.code_bridge import _nested, _usage
from lazytools.code_bridge._launch import BRIDGE_GATED

if TYPE_CHECKING:  # pragma: no cover - typing only
    from claude_agent_sdk.types import HookContext, HookInput, HookJSONOutput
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


def _report_claude_activity(
    on_activity: Callable[..., None], message: Any, on_usage: Callable[[Any], None] | None = None,
) -> None:
    """Report one SDK message, with the tool calls it starts or finishes.

    Messages are recognised by the SDK's type names, not by importing them: the
    Claude Agent SDK is an optional extra, and this runs on every engine event.
    """
    if on_usage is not None:
        on_usage(message)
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
    *, policy_release_report: Path | str | None = None, auto: bool = False,
    on_activity: Callable[..., None] | None = None,
    on_usage: Callable[[Any], None] | None = None,
) -> Any:
    """Agent SDK client which adds job-scoped no-attribution settings."""
    from lazybridge.engines.claude_code.sdk_client import AgentSdkClient

    async def deny_nested_launch(
        payload: HookInput, _tool_id: str | None, _context: HookContext,
    ) -> HookJSONOutput:
        if payload["hook_event_name"] != "PreToolUse":
            return {}
        command = payload["tool_input"].get("command")
        if isinstance(command, str) and _nested.blocks_command(command):
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": _nested.DENIAL,
            }}
        return {}

    class JobScopedSettingsClient(AgentSdkClient):
        @staticmethod
        def _report_session_id(options: Any, message: Any) -> None:
            if on_activity is not None:
                _report_claude_activity(on_activity, message, on_usage)
            AgentSdkClient._report_session_id(options, message)

        @staticmethod
        def _sdk_options(options: Any) -> Any:
            sdk_options = AgentSdkClient._sdk_options(options)
            from claude_agent_sdk import HookMatcher

            settings = json.loads(sdk_options.settings) if sdk_options.settings else {}
            settings.update(CLAUDE_NO_ATTRIBUTION_SETTINGS)
            if auto and options.effective_policy is not None:
                # The SDK adapter rebuilds the governed options. Keep its tools and hooks.
                from lazybridge.engines.coding import AUTO_DENY

                sdk_options = replace(
                    sdk_options, permission_mode="auto",
                    disallowed_tools=sorted(set(sdk_options.disallowed_tools) | set(AUTO_DENY)),
                )
            hooks = dict(sdk_options.hooks or {})
            hooks["PreToolUse"] = [HookMatcher(matcher="Bash", hooks=[deny_nested_launch]),
                                   *hooks.get("PreToolUse", [])]
            return replace(sdk_options, settings=json.dumps(settings), hooks=hooks,
                           env={**sdk_options.env, _nested.JOB_ENV: "1"})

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


def _codex_publishing_env(cwd: str, env: dict[str, str]) -> dict[str, str]:
    """Build read-only, job-scoped Git and GitHub publishing overrides."""
    disabled_url = "lazytools-push-disabled:"
    git = ["git", "-C", cwd]
    remote_config = subprocess.run(
        [*git, "config", "--null", "--get-regexp", r"^remote\..*\.(push)?url$"],
        env=env, encoding="utf-8", capture_output=True, timeout=15, check=False,
    )
    if remote_config.returncode != 1:  # Git returns 1 when no keys match.
        remote_config.check_returncode()
    remote_keys = {entry.partition("\n")[0] for entry in remote_config.stdout.split("\0") if entry}
    remotes = {key.rsplit(".", 1)[0] for key in remote_keys}
    git_config = [
        (f"url.{disabled_url}.pushInsteadOf", ""),
        ("credential.helper", ""),
        ("core.sshCommand", "false"),
    ]
    for remote in sorted(remotes):
        pushurl = f"{remote}.pushurl"
        if pushurl in remote_keys:
            # Git keeps all push URLs unless an empty entry clears the list.
            git_config.append((pushurl, ""))
        git_config.append((pushurl, disabled_url))

    start = int(env.get("GIT_CONFIG_COUNT") or "0")
    publishing_env = {
        "GH_TOKEN": "lazytools-disabled",
        "GH_ENTERPRISE_TOKEN": "lazytools-disabled",
        "GH_HOST": "lazytools-disabled.invalid",
        # This must be an environment override as well as core.sshCommand: a
        # longer user pushInsteadOf can win over our empty-prefix rewrite, and
        # it also applies to direct URLs and remotes created after launch.
        # Git gives GIT_SSH_COMMAND precedence over core.sshCommand, so SSH is
        # fail-closed even when the parent exported its own command. HTTPS is
        # cut off separately by the empty credential helper, disabled prompts,
        # and neutralised GitHub tokens.
        "GIT_SSH_COMMAND": "false",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": str(start + len(git_config)),
    }
    for index, (key, value) in enumerate(git_config, start):
        publishing_env[f"GIT_CONFIG_KEY_{index}"] = key
        publishing_env[f"GIT_CONFIG_VALUE_{index}"] = value
    for key in sorted(remote_keys):
        if key.endswith(".pushurl"):
            # Older Git releases do not support clearing an existing push URL.
            resolved = subprocess.check_output(
                [*git, "remote", "get-url", "--push", "--all", "--", key[len("remote."):-len(".pushurl")]],
                env={**env, **publishing_env}, encoding="utf-8", timeout=15,
            )
            if resolved.splitlines() != [disabled_url]:
                raise RuntimeError("Git could not disable the configured push URLs for this Codex job.")
    return publishing_env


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
    on_usage: Callable[[dict[str, int]], None] | None = None,
) -> Any:
    """A ``CodexEngine`` for one foreground bridge job.

    Live web search is set explicitly rather than inherited from the user's
    ``~/.codex/config.toml``, so a job can research what it is building
    whatever that file says.

    ``temp_dir`` -- the job's own temp directory (``_tempdir``), already
    vetted -- is an extra writable root. Sandbox network access stays off for
    legacy jobs. In auto mode, the native reviewer handles escalation, and
    the app-server gets its own Git and GitHub publishing overrides."""
    from lazybridge.engines.codex.app_server import CodexAppServerClient
    from lazybridge.engines.coding import CodingAgentConfig

    from lazytools.connectors.code_support._codex import resolve_codex_bin

    class JobClient(CodexAppServerClient):
        def _spawn_command(self, config_overrides: tuple[str, ...] = ()) -> tuple[str, ...]:
            if launch.report is None and not shell:
                config_overrides = (*config_overrides, "features.shell_tool=false")
            return super()._spawn_command(config_overrides)

        async def _run_with_startup_retry(self, **kwargs: Any) -> Any:
            if launch.auto or shell:
                process_options = kwargs.get("process_options") or {}
                env = dict(process_options.get("env", os.environ))
                publishing_env = await asyncio.to_thread(_codex_publishing_env, cwd, env) if launch.auto else {}
                shell_overrides = {**publishing_env, **({_nested.JOB_ENV: "1"} if shell else {})}
                kwargs["process_options"] = {**process_options, "env": {**env, **shell_overrides}}
                # Restore inherited key names if Codex drops *KEY*. Their
                # values stay in the inherited environment, off the command line.
                shell_env = {
                    **{f"GIT_CONFIG_KEY_{index}": env[f"GIT_CONFIG_KEY_{index}"]
                       for index in range(int(env.get("GIT_CONFIG_COUNT") or "0")) if launch.auto},
                    **shell_overrides,
                }
                if (admitted := kwargs.get("policy_launch")) is None:
                    kwargs["config_overrides"] = (
                        *kwargs["config_overrides"],
                        *(f"shell_environment_policy.set.{key}={json.dumps(value, ensure_ascii=False)}"
                          for key, value in shell_env.items()),
                    )
                else:
                    # The governed transport passes thread config instead of CLI overrides.
                    shell_policy = admitted.config["shell_environment_policy"]
                    admitted.config = {
                        **admitted.config,
                        "shell_environment_policy": {
                            **shell_policy,
                            "set": {**shell_policy.get("set", {}), **shell_env},
                            "filters": {
                                **shell_policy["filters"], **dict.fromkeys(shell_env, "include"),
                            },
                        },
                    }
            return await super()._run_with_startup_retry(**kwargs)

        async def run(self, *, progress: dict[str, Any] | None = None, **kwargs: Any) -> Any:
            engine_activity = progress.get("on_activity") if progress is not None else None
            reported_thread_id = kwargs.get("thread_id")
            home = state_dir if launch.report is not None else Path(
                os.environ.get("CODEX_HOME", Path.home() / ".codex")
            )
            initial_thread_id = reported_thread_id
            initial_turn = (
                _usage.codex_turn_count(home, initial_thread_id) if initial_thread_id else 0
            )
            if on_activity is not None and progress is not None:
                def report_activity() -> None:
                    if engine_activity is not None:
                        engine_activity()
                    on_activity()

                progress["on_activity"] = report_activity
            try:
                result = await super().run(progress=progress, **kwargs)
                reported_thread_id = getattr(result, "thread_id", None) or reported_thread_id
                return result
            finally:
                # The app server publishes the durable thread id through
                # ``progress`` before a turn is sent.  A timeout or transport
                # failure can therefore leave real counters in its rollout
                # even though no result object was returned.
                if progress is not None:
                    reported_thread_id = progress.get("thread_id") or reported_thread_id
                if on_usage is not None and reported_thread_id:
                    after_turn = initial_turn if reported_thread_id == initial_thread_id else 0
                    reasoning_tokens = _usage.codex_reasoning_tokens(
                        home, reported_thread_id, after_turn=after_turn,
                    )
                    if reasoning_tokens:
                        on_usage({"reasoning_tokens": reasoning_tokens})
                if on_activity is not None and progress is not None:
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
    config = CodingAgentConfig.writer(gate, auto=launch.auto)
    config = replace(config, codex=replace(
        config.codex, sandbox=native["sandbox_mode"], approval_policy="on-request" if shell or launch.auto else "never",
        web_search=native["web_search"], writable_roots=writable_roots,
        preapprove_dynamic_tools=launch.mode == BRIDGE_GATED and launch.policy.profile == "read",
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
        executable = resolve_codex_bin()
        command = (executable, "app-server") if executable else None
        client = JobClient(command)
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
    max_turns: int = DEFAULT_CLAUDE_MAX_TURNS,
    temp_dir: str | None = None,
    on_activity: Callable[..., None] | None = None,
    on_usage: Callable[[Any], None] | None = None,
) -> Any:
    """A ``ClaudeCodeEngine`` for one foreground bridge job with confined file tools.

    ``temp_dir`` (the job's own, vetted temp directory) becomes a second file
    root, so helper files can be created there with Write as the
    instructions ask (:func:`claude_writer_instructions`)."""
    from lazybridge.engines.coding import CodingAgentConfig

    permissions = launch.compiled["settings"]["permissions"]
    extra = [name for name in permissions["allow"] if name in {"Write", "Edit"}]
    denied = set(permissions["deny"])
    if launch.mode == BRIDGE_GATED and "shell" in launch.policy.tool_classes:
        extra.append("Bash")
        denied.remove("Bash")
    writable = "edit" in launch.policy.tool_classes
    claude = CodingAgentConfig.writer(gate, auto=launch.auto, web="web" in launch.policy.tools).claude
    ask = claude.ask_tools
    if launch.auto:
        from lazytools.code_bridge._coder import TIERS
        from lazytools.code_bridge._coder_actions import TICKET_COMMANDS

        sensitive = (
            f"Bash({' '.join(command)}:*)"
            for kind, commands in TICKET_COMMANDS.items()
            if TIERS.get(kind) == "sensitive"
            for command in commands
        )
        ask = tuple(dict.fromkeys((*ask, *sensitive, "Bash(Remove-Item:*)")))
    config = CodingAgentConfig(
        claude=replace(
            claude,
            preapprove_application_tools=launch.mode == BRIDGE_GATED and launch.policy.profile == "read",
            extra_tools=tuple(extra),
            disallowed_tools=tuple(sorted(denied.union(claude.disallowed_tools))),
            ask_tools=ask,
        ),
        approval_gate=gate,
    )
    kwargs: dict[str, Any] = {}
    if model:
        kwargs["model"] = model
    # Never inherit attribution behaviour from the operator's global Claude
    # settings. The client injects both legacy and current keys into this
    # job's SDK options, including policy-release jobs.
    kwargs["client"] = _claude_client(
        policy_release_report=launch.report, auto=launch.auto, on_activity=on_activity, on_usage=on_usage
    )
    return _make_claude_engine(
        **kwargs,
        reasoning_effort=effort,
        cwd=cwd,
        file_roots=[cwd, temp_dir] if writable and temp_dir else [cwd],
        system=claude_writer_instructions(temp_dir) if extra and "Bash" in extra else None,
        web="web" in launch.policy.tools,
        max_turns=max_turns,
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
    "claude_writer_instructions",
    "resolve_cwd",
]
