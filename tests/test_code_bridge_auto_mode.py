"""Writer approval modes through the local CLI and the native client seams."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime

import pytest
from lazybridge.engines.codex import app_server
from lazybridge.engines.codex.policy_launch import runtime_revision
from lazybridge.engines.coding import AUTO_ASK, AUTO_DENY, TerminalApprovalGate
from lazybridge.engines.sessions import SessionRegistry
from lazybridge.ext.approval import TieredGate
from lazybridge.policy.codex_admission import LAUNCH_PATH, REQUIRED_PROBES

import _code_bridge_fakes as fakes
from lazytools.code_bridge import _engines, _launch, _nested, cli
from lazytools.code_bridge._mcp import CodeBridgeTools


@pytest.fixture
def local_job(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("LAZYBRIDGE_SESSIONS_FILE", str(tmp_path / "sessions.json"))
    db = ["--db", str(tmp_path / "jobs.sqlite")]

    def run(engine, *flags):
        code = cli.main([
            "run", "--engine", engine, "--where", "local", "--cwd", str(repo), "--root", str(tmp_path),
            "--task", "Check the workspace", "--no-brief-check", "--json", *db, *flags,
        ])
        output = capsys.readouterr()
        assert code == 0, output
        job = json.loads(output.out.splitlines()[0])
        return job["job_id"], output.err

    return repo, db, run


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize(("flags", "auto"), [((), True), (("--strict",), False), (("--profile", "review"), False)])
def test_run_uses_explicit_writer_mode(local_job, monkeypatch, capsys, engine, flags, auto):
    repo, db, run = local_job
    script = fakes.install(monkeypatch)
    job_id, _ = run(engine, *flags)
    config = script.kwargs["config"]
    assert isinstance(config.approval_gate.gate, TieredGate)
    if engine == "claude":
        assert config.claude.permission_mode == ("auto" if auto else "default")
        if auto:
            assert {
                *AUTO_ASK, "Bash(git rm:*)", "Bash(gh api:*)", "Bash(remove-item:*)", "Bash(Remove-Item:*)",
            } <= set(config.claude.ask_tools)
        else:
            assert config.claude.ask_tools == ()
        assert set(AUTO_DENY).intersection(config.claude.disallowed_tools) == (set(AUTO_DENY) if auto else set())
        assert script.kwargs["file_roots"][0] == str(repo.resolve())
        assert ("Bash" in config.claude.extra_tools) == ("review" not in flags)
    else:
        assert config.codex.approvals_reviewer == ("auto_review" if auto else "user")
        assert config.codex.approval_policy == ("never" if "review" in flags else "on-request")
    mode = "auto" if auto else "strict"
    for args in (["status", job_id], ["jobs", "--all"]):
        assert cli.main([*args, *db]) == 0
        assert f"mode={mode}" in capsys.readouterr().out
        assert cli.main([*args, *db, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["approval_mode"] == mode


def test_detach_keeps_strict_mode_in_worker(local_job, monkeypatch, capsys):
    _repo, db, run = local_job
    script = fakes.install(monkeypatch)
    calls = []

    def spawn(argv, _log):
        calls.append(argv)
        return os.getpid()

    monkeypatch.setattr(cli, "_spawn_detached", spawn)
    job_id, _ = run("claude", "--detach", "--strict")
    assert "--strict" in calls[0]
    assert cli.main(calls[0][3:]) == 0
    assert script.kwargs["config"].claude.permission_mode == "default"
    capsys.readouterr()
    assert cli.main(["status", job_id, *db, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["approval_mode"] == "strict"


@pytest.mark.parametrize("strict", [False, True])
def test_mcp_submit_forwards_strict(tmp_path, monkeypatch, strict):
    bridge = CodeBridgeTools(root=str(tmp_path))

    def call(argv, _timeout):
        assert ("--strict" in argv) == strict
        return {"ok": True, "job_id": "test-job"}

    monkeypatch.setattr(bridge, "_call", call)
    options = {"strict": True} if strict else {}
    assert bridge.code_bridge_submit("Check the workspace", cwd=str(tmp_path), engine="codex", where="local", **options)["ok"]


def test_codex_legacy_edit_only_uses_auto_reviewer(tmp_path):
    launch = _launch.resolve_launch("codex", tmp_path, "edit", None, "legacy")
    engine = _engines.build_codex_engine(
        cwd=str(tmp_path), gate=TerminalApprovalGate(), model=None, effort=None, thread_id=None,
        session_alias=None, session_registry=SessionRegistry(tmp_path / "sessions.json"),
        launch=launch, state_dir=tmp_path / "state",
    )
    assert engine.config.codex.approvals_reviewer == "auto_review"
    assert engine.config.codex.approval_policy == "on-request"


@pytest.mark.parametrize("push_config", ["pushurl", "longer-pushInsteadOf"])
def test_codex_auto_push_block_and_review_events(local_job, monkeypatch, capsys, push_config):
    repo, db, run = local_job

    def git(*args, env=None):
        return subprocess.check_output(["git", "-C", str(repo), *args], env=env, text=True).strip()

    git("init")
    git("commit", "--allow-empty", "-m", "Local push test")
    bare = repo.parent / "bare.git"
    git("init", "--bare", str(bare))
    remote = "https://example.invalid/bare.git"
    name = "mixed.Case"
    git("remote", "add", name, remote)
    if push_config == "pushurl":
        git("config", "--add", f"remote.{name}.pushurl", bare.as_posix())
        git("config", "--add", f"remote.{name}.pushurl", bare.as_uri())
    else:
        git("config", "--add", f"url.{bare.parent.as_posix()}/.pushInsteadOf", "https://example.invalid/")
    assert git("remote", "get-url", "--push", name) == bare.as_posix()
    config_before = (repo / ".git" / "config").read_bytes()
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "test.inherited")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "preserved")
    monkeypatch.setenv("GH_TOKEN", "parent-token")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "parent-enterprise-token")
    monkeypatch.setenv("GH_HOST", "enterprise.example")
    requests = []

    async def transport(_client, _state, **kwargs):
        requests.append(kwargs)
        if kwargs["approvals_reviewer"] == "auto_review":
            observe = kwargs["progress"]["on_auto_approval_review"]
            for status, command in [("approved", "pytest"), ("denied", "git push")]:
                observe({
                    "review_id": status, "status": status, "action": {"type": "command", "command": command},
                    "rationale": f"test {status}",
                })
        return app_server.CodexRunResult(text="done")

    monkeypatch.setattr(app_server.CodexAppServerClient, "_run_once", transport)
    job_id, log = run("codex")
    assert requests[0]["approvals_reviewer"] == "auto_review"
    env = requests[0]["process_options"]["env"]
    assert git("remote", "get-url", "--push", "--all", name, env=env) == "lazytools-push-disabled:"
    push = subprocess.run(
        ["git", "-C", str(repo), "push", name, "HEAD:refs/heads/blocked"],
        env=env, capture_output=True, timeout=15, check=False,
    )
    assert push.returncode != 0
    assert git("--git-dir", str(bare), "for-each-ref") == ""
    assert env["GIT_CONFIG_KEY_1"] == "url.lazytools-push-disabled:.pushInsteadOf"
    assert env["GIT_CONFIG_VALUE_1"] == ""
    assert env["GH_TOKEN"] == "lazytools-disabled"
    assert env["GH_ENTERPRISE_TOKEN"] == "lazytools-disabled"
    assert env["GH_HOST"] == "lazytools-disabled.invalid"
    assert env["GIT_SSH_COMMAND"] == "false"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    shell_keys = [
        "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_HOST", "GIT_SSH_COMMAND", "GIT_TERMINAL_PROMPT", "GIT_CONFIG_COUNT",
    ]
    shell_keys.extend(f"GIT_CONFIG_KEY_{index}" for index in range(int(env["GIT_CONFIG_COUNT"])))
    shell_keys.extend(f"GIT_CONFIG_VALUE_{index}" for index in range(1, int(env["GIT_CONFIG_COUNT"])))
    for key in shell_keys:
        assert f"shell_environment_policy.set.{key}={json.dumps(env[key])}" in requests[0]["config_overrides"]
    assert 'shell_environment_policy.set.GIT_CONFIG_VALUE_0="preserved"' not in requests[0]["config_overrides"]
    assert git("config", "test.inherited", env=env) == "preserved"
    assert git("config", "credential.helper", env=env) == ""
    assert git("config", "core.sshCommand", env=env) == "false"
    assert git("remote", "get-url", name, env=env) == remote
    assert git("remote", "get-url", "--push", name) == bare.as_posix()
    assert (repo / ".git" / "config").read_bytes() == config_before
    assert os.environ["GH_TOKEN"] == "parent-token"
    assert os.environ["GIT_CONFIG_COUNT"] == "1"

    assert cli.main(["result", job_id, *db, "--json"]) == 0
    reviews = json.loads(capsys.readouterr().out)["codex_auto_reviews"]
    assert [(review["status"], review["action"]["command"]) for review in reviews] == [
        ("approved", "pytest"), ("denied", "git push"),
    ]
    assert all(review["event_type"] == "codex_auto_approval_review" for review in reviews)
    assert "codex_auto_approval_review" in log
    assert cli.main(["result", job_id, *db]) == 0
    out = capsys.readouterr().out
    assert "approved" in out and "pytest" in out and "denied" in out and "git push" in out

    run("codex", "--strict")
    assert requests[1]["approvals_reviewer"] == "user"
    assert requests[1]["process_options"]["env"][_nested.JOB_ENV] == "1"
    assert f'shell_environment_policy.set.{_nested.JOB_ENV}="1"' in requests[1]["config_overrides"]


def test_codex_auto_push_block_covers_runtime_remote_and_direct_url(local_job, tmp_path, monkeypatch):
    repo, _db, run = local_job
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--allow-empty", "-m", "Blocked runtime push"],
        check=True, capture_output=True,
    )
    bare = tmp_path / "destination.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    global_config = tmp_path / "global.gitconfig"
    global_config.write_text(
        f'[url "ssh://localhost{bare.parent.as_posix()}/"]\n'
        '    pushInsteadOf = https://example.invalid/runtime/\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    requests = []

    async def transport(_client, _state, **kwargs):
        requests.append(kwargs)
        return app_server.CodexRunResult(text="done")

    monkeypatch.setattr(app_server.CodexAppServerClient, "_run_once", transport)
    run("codex")
    env = requests[0]["process_options"]["env"]
    runtime_url = "https://example.invalid/runtime/destination.git"
    subprocess.run(["git", "-C", str(repo), "remote", "add", "runtime", runtime_url], check=True, env=env)

    for destination in ("runtime", runtime_url):
        push = subprocess.run(
            ["git", "-C", str(repo), "push", destination, "HEAD:refs/heads/escaped"],
            env=env, capture_output=True, timeout=15, check=False,
        )
        assert push.returncode != 0
    refs = subprocess.check_output(["git", "--git-dir", str(bare), "for-each-ref"], text=True)
    assert refs == ""


def test_governed_codex_preserves_admission_with_job_environment(local_job, tmp_path, monkeypatch):
    _repo, _db, run = local_job
    document = _launch.load_profiles()
    report = tmp_path / "report.json"
    report.write_text(json.dumps({
        "schema": 1, "launch_path": LAUNCH_PATH, "runtime_revision": runtime_revision(app_server.codex_executable()),
        "policy_version": document.version, "policy_revision": document.revision,
        "checked_at": datetime.now(UTC).isoformat(),
        "matrix": [{"profile": "edit", "network": "off", "status": "green", "tool_classes": ["edit", "read"],
                    "probes": {probe: {"passed": True} for probe in REQUIRED_PROBES}}],
    }), encoding="utf-8")
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_CODEX_RELEASE_REPORT", str(report))
    requests = []

    async def transport(_client, _state, **kwargs):
        requests.append(kwargs)
        return app_server.CodexRunResult(text="done")

    monkeypatch.setattr(app_server.CodexAppServerClient, "_run_once", transport)
    run("codex", "--profile", "edit")
    request, = requests
    admitted = request["policy_launch"]
    admitted_config = admitted.compiled["config_overrides"]
    assert request["approval_policy"] == "never"
    assert admitted.config["features"]["shell_tool"] is False
    assert request["approvals_reviewer"] == "user"
    env = request["process_options"]["env"]
    assert env["CODEX_HOME"] == str(admitted.home_path)
    assert env["GH_TOKEN"] == "lazytools-disabled"
    shell_policy = admitted.config["shell_environment_policy"]
    injected = {key: value for key, value in env.items() if key.startswith(("GH_", "GIT_"))}
    assert shell_policy["set"] == injected
    assert shell_policy["filters"] == {
        **admitted_config["shell_environment_policy"]["filters"], **dict.fromkeys(injected, "include"),
    }
    assert "set" not in admitted_config["shell_environment_policy"]


@pytest.mark.parametrize("auto", [True, False])
def test_governed_claude_sdk_keeps_compiled_confinement(tmp_path, auto):
    pytest.importorskip("claude_agent_sdk")
    from lazybridge.engines.claude_code.protocol import ClaudeSdkOptions

    policy = _launch.resolve("edit", _launch.TaskGrant(tmp_path, {"tool_classes": ("read", "edit")}, "off", "local"),
                             _launch.load_profiles())
    gate = object()
    options = ClaudeSdkOptions(effective_policy=policy, ask_tools=AUTO_ASK if auto else (), approval_gate=gate)
    sdk = _engines._claude_client(auto=auto)._sdk_options(options)

    assert sdk.permission_mode == ("auto" if auto else "dontAsk")
    assert ("Bash" in sdk.disallowed_tools) and "Bash" not in sdk.tools
    assert "Write" in sdk.allowed_tools
    assert any(hook.matcher and "Write" in hook.matcher for hook in sdk.hooks["PreToolUse"])
    assert (sdk.can_use_tool is not None) == auto
    settings = json.loads(sdk.settings)["permissions"]
    assert settings.get("ask", []) == (list(AUTO_ASK) if auto else [])
    assert set(AUTO_DENY).intersection(sdk.disallowed_tools) == (set(AUTO_DENY) if auto else set())
