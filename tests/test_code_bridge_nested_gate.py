"""Exercise nested launch rules and native engine seams with fake requests."""

import json
import sys

import pytest
from lazybridge.engines.coding import ApprovalRequest

from lazytools.code_bridge import _engines, _nested, cli
from lazytools.code_bridge._approvals import BridgeGate


class NoTicket:
    async def ask(self, prompt):
        pytest.fail(f"nested command reached the ticket queue: {prompt}")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,name", [("tool", "Bash"), ("command", "codex-shell")])
@pytest.mark.parametrize("command", [
    "lazytools-code-bridge run --where cloud",
    "lazytools-code-bridge dispatch a-project",
    "lazytools-code-bridge quick --task example",
    "lazytools-code-bridge apply task123",
    "lazytools-code-bridge cloud exec",
    "python -m lazytools.code_bridge run --where cloud",
    'py -3.11 -m lazytools.code_bridge run --where cloud',
    r'& "C:\Program Files\Python\python.exe" -I -m lazytools.code_bridge quick',
    "python3 -m lazytools.code_bridge models --probe-claude",
    "powershell.exe -NoProfile -Command 'py -m lazytools.code_bridge run --where cloud'",
    "echo ready && bash -lc 'codex cloud exec --env test'",
    "cmd.exe /c claude --cloud test",
    "git status; claude -p --cloud test",
    "cd repo # go\nlazytools-code-bridge run y",
    "git status # check\r\ncodex cloud exec x",
    "echo a#b; codex cloud exec x",
    "echo 'a # b' # comment\nclaude --cloud x",
    "cat <<EOF # docs\nordinary text\nEOF\ncodex cloud exec x",
    "cat <<EOF\nordinary text\nEO\\\nF\ncodex cloud exec x",
    "cat <<'EOF'; claude --cloud x\nordinary text\nEOF",
])
async def test_nested_launch_hard_denial_precedes_tickets(kind, name, command):
    gate = BridgeGate(channel=NoTicket(), rules=(), writer=True, auto=True)
    request = ApprovalRequest(provider="codex" if kind == "command" else "claude-code", kind=kind,
                              name=name, arguments={"command": command})
    decision = await gate(request)
    assert decision.action == "deny"
    assert "Read the code or use tests" in decision.message
    assert gate.log[-1].tier == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "lazytools-code-bridge --help", "lazytools-code-bridge run --help",
    "lazytools-code-bridge status task123", "lazytools-code-bridge jobs",
    "lazytools-code-bridge result task123", "lazytools-code-bridge models",
])
async def test_read_only_bridge_command_can_run_without_ticket(command):
    gate = BridgeGate(channel=NoTicket(), rules=(), writer=True)
    decision = await gate(ApprovalRequest(provider="claude-code", kind="tool", name="Bash", arguments={"command": command}))
    assert decision.action == "allow"


@pytest.mark.parametrize("command", [
    "./lazytools-code-bridge --help",
    "python '-cprint(123)' -m lazytools.code_bridge --help",
    "python -c x -m lazytools.code_bridge status",
    "python -m lazytools.code_bridge --help",
    "python -m lazytools.code_bridge status task123",
    "py -m lazytools.code_bridge run --help",
    "python -I -m lazytools.code_bridge jobs",
])
@pytest.mark.parametrize("policy", [{"writer": True}, {"profile": "review"}])
def test_untrusted_invocation_does_not_get_read_only_bridge_permission(command, policy):
    gate = BridgeGate(channel=NoTicket(), rules=(), **policy)
    request = ApprovalRequest(provider="claude-code", kind="tool", name="Bash",
                              arguments={"command": command})
    assert gate._match(request).tier == "ask"


@pytest.mark.parametrize("command", [
    "echo 'lazytools-code-bridge run'",
    "echo ';' codex cloud exec x",
    "echo '<<EOF'; git status",
    "echo text # ; codex cloud exec x\n git status",
    "cat > docs/x.md <<'EOF'\nlazytools-code-bridge run --detach\nEOF",
    "git commit -F - <<EOF\nlazytools-code-bridge run now queues\nEOF",
    "cat <<-\"FIRST\" 3<<'SECOND END'\n\tclaude --cloud x\n\tFIRST\ncodex cloud exec x\nSECOND END",
    "cat <<'EOF'\n'unterminated quote in prose\nclaude --cloud x\nEOF\n# codex cloud exec x",
    "cat <<EOF\ncontinued line\\\nEOF\ncodex cloud exec x\nEOF",
    "bash <<'EOF'\nlazytools-code-bridge run x\nEOF",
    "codex cloud status abc",
    "claude --version",
])
def test_reading_or_printing_a_launch_surface_is_not_a_launch(command):
    assert not _nested.blocks_command(command)


@pytest.mark.asyncio
@pytest.mark.parametrize("auto", [False, True])
async def test_claude_blocks_launch_even_when_the_sdk_does_not_consult_the_gate(auto):
    pytest.importorskip("claude_agent_sdk")
    from lazybridge.engines.claude_code.protocol import ClaudeSdkOptions

    opts = _engines._claude_client(auto=auto)._sdk_options(ClaudeSdkOptions())
    bash = next(matcher.hooks[0] for matcher in opts.hooks["PreToolUse"] if matcher.matcher == "Bash")
    payload = {"hook_event_name": "PreToolUse", "tool_input": {
        "command": "py -m lazytools.code_bridge run --where cloud",
    }}
    context = {"signal": None}
    result = await bash(payload, "call", context)
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert result["hookSpecificOutput"]["permissionDecisionReason"] == _nested.DENIAL
    payload["tool_input"]["command"] = "lazytools-code-bridge --help"
    assert await bash(payload, "call", context) == {}
    assert opts.env[_nested.JOB_ENV] == "1"


def test_fake_claude_client_can_be_built_without_the_optional_sdk(monkeypatch):
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)
    assert _engines._claude_client() is not None


def test_inherited_job_marker_blocks_cli_launch_but_keeps_help_and_reads(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(_nested.JOB_ENV, "1")
    monkeypatch.setattr(cli, "_cmd_run", lambda _: pytest.fail("nested run reached launcher"))
    db = ["--db", str(tmp_path / "jobs.sqlite")]
    assert cli.main(["run", "--engine", "codex", "--task", "nested", *db]) == 2
    assert _nested.DENIAL in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        cli.main(["run", "--help"])
    assert exc.value.code == 0
    assert cli.main(["jobs", "--all", "--json", *db]) == 0


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_inherited_job_marker_blocks_bridge_cloud_entry_point(engine, monkeypatch, capsys):
    monkeypatch.setenv(_nested.JOB_ENV, "1")
    monkeypatch.setattr(cli, "_cmd_run_cloud", lambda _: pytest.fail("nested run reached cloud launcher"))
    assert cli.main(["run", "--where", "cloud", "--engine", engine, "--allow-cloud", "--task", "nested"]) == 2
    assert _nested.DENIAL in capsys.readouterr().err


def test_legacy_ticket_without_provider_reason_gets_a_reason(tmp_path, capsys):
    db = tmp_path / "jobs.sqlite"
    queue = cli._store.build_approval_queue(cli._store.build_store(db))
    queue.create_ticket(task_id="job", prompt='Approval for Bash\narguments: {"command": "other"}')
    assert cli.main(["pending", "--db", str(db), "--json"]) == 0
    ticket, = json.loads(capsys.readouterr().out)
    assert ticket["command"] == "other"
    assert ticket["reason"]
