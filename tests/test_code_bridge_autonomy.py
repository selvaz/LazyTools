from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from lazybridge.engines.coding import ApprovalDecision, ApprovalRequest
from lazybridge.ext.approval import CardApproval
from lazybridge.policy import CardMatcher

import _code_bridge_fakes as fakes
from lazytools.code_bridge import _coder, _coder_actions, _credentials, _registry, _store, cli
from lazytools.code_bridge._approvals import RejectionReasonGate
from test_code_bridge_coder_cards import request
from test_code_bridge_continuations import git


@pytest.mark.parametrize(("command", "kind"), [
    ("git add -- src/file.py", "git_local"),
    ('git commit -m "Record changes"', "git_local"),
    ("git push origin feature/work", "git_push_job_branch"),
    ("git push origin another-branch", "unknown"),
    ("git push origin trunk", "push_default_branch"),
    ("git push origin main", "push_default_branch"),
    ("gh pr create --fill", "gh_pr_create"),
    ("gh pr merge 17 --squash", "gh_pr_merge"),
    ("rm -rf -- scratch", "delete_files"),
    ("python -m pip install example", "package_install"),
    ("git ls-remote origin", "network_other"),
    ("schtasks /Run /TN Daily", "production_task"),
    (r'Remove-Item -LiteralPath "C:\ProgramData\service\cache"', "production_task"),
    ("npm install --prefix=/srv/production", "production_task"),
    ("gh issue comment 17 --body approved", "payment_or_external_post"),
    ("gh api repos/example/name/issues/17/comments -f body=hello", "payment_or_external_post"),
    ("stripe payment_intents create", "payment_or_external_post"),
    ("git status && gh pr merge 17", "unknown"),
    ("arbitrary-command", "unknown"),
    ("git status --short", "checks_in_checkout"),
    ("sed -n 1,20p src/file.py", "checks_in_checkout"),
    ("python -m pytest -q tests/test_file.py", "checks_in_checkout"),
    (r"D:\venv\Scripts\python.exe -m ruff check src", "checks_in_checkout"),
    ("python -m pytest -q 2>&1", "checks_in_checkout"),
    ("python -c \"print(open('src/file.py').read())\"", "unknown"),
    ('git commit -m "python -m pytest"', "git_local"),
    ("git add src/file.py > added.txt", "unknown"),
    ("cat input.txt > prod/config.txt", "production_task"),
    ("python -m pytest -q 2> production/x.log", "production_task"),
    ("python -m pytest -q > out.log", "checks_in_checkout"),
    ("git fetch origin", "network_other"),
])
def test_ticket_classification(command, kind):
    assert _coder_actions.ticket_class(
        command, job_branch="feature/work", default_branch="trunk", powershell=True,
    ) == kind


def test_owner_can_select_autonomy_preset(tmp_path, provision_bridge_approver, capsys):
    registry = tmp_path / "registry.sqlite"
    provision_bridge_approver(registry)
    command = ["approver-credential", "autonomy", "--registry-db", str(registry)]

    assert cli.main([*command, "--mode", "total", "--preset", "with-production"]) == 0
    capsys.readouterr()
    assert cli.main([*command, "--show"]) == 0
    output = capsys.readouterr().out
    assert "total" in output and "with-production" in output and "gh_pr_merge" in output
    assert "production_task" not in output


@pytest.mark.parametrize(("preset", "floor"), [
    ("solo-dev", {"unknown", "payment_or_external_post"}),
    ("with-production", {"production_task", "payment_or_external_post", "delete_files", "push_default_branch", "unknown"}),
])
def test_packaged_autonomy_presets(preset, floor):
    assert _coder.delegated_classes("supervised", preset) == {
        "git_local", "git_push_job_branch", "gh_pr_create", "checks_in_checkout", "checkout_local",
    } | ({"edit_in_checkout"} if preset == "solo-dev" else set())
    assert _coder.delegated_classes("total", preset) == _coder_actions.TICKET_COMMANDS.keys() - floor


def test_autonomy_mode_changes_require_owner_credential(tmp_path, provision_bridge_approver, capsys):
    registry = tmp_path / "registry.sqlite"
    other_registry = tmp_path / "other.sqlite"
    command = ["approver-credential", "autonomy", "--registry-db", str(registry), "--mode"]
    owner_file = provision_bridge_approver(registry)
    assert cli.main([*command, "supervised"]) == 0
    original = _coder.show(registry)

    owner_file.unlink()
    assert cli.main([*command, "total"]) == 1
    assert "credential is missing" in capsys.readouterr().err
    assert _coder.show(registry) == original

    wrong_file = provision_bridge_approver(other_registry)
    owner_file.write_bytes(wrong_file.read_bytes())
    if os.name != "nt":
        owner_file.chmod(0o600)
    for mode in ("supervised", "total"):
        assert cli.main([*command, mode]) == 1
        assert "requires an owner credential" in capsys.readouterr().err
    assert _coder.show(registry) == original


def test_autonomy_refuses_registry_in_a_checkout(tmp_path, provision_bridge_approver, capsys):
    git(tmp_path, "init")
    registry = tmp_path / "registry.sqlite"
    provision_bridge_approver(registry)
    assert cli.main([
        "approver-credential", "autonomy", "--registry-db", str(registry), "--mode", "total",
    ]) == 1
    assert "Owner approval state must be outside Git checkouts" in capsys.readouterr().err
    assert not _coder.show(registry).cards


@pytest.fixture
def autonomy_registry(tmp_path, provision_bridge_approver, monkeypatch):
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.delenv("GH_HOST", raising=False)
    fakes.install_fake_gh(tmp_path / "bin", monkeypatch)
    # A local bare remote stands in for github.com/example/autonomy.
    remotes = (tmp_path / "remotes").as_posix()
    bare = f"{remotes}/example/autonomy.git"
    git(tmp_path, "init", "--bare", bare)
    monkeypatch.setattr(_coder_actions, "_GITHUB_REMOTE", re.compile(
        rf"(?:https://github\.com/|{re.escape(remotes)}/)([\w.-]+/[\w.-]+)",
    ))
    cwd = tmp_path / "checkout"
    cwd.mkdir()
    git(cwd, "init")
    git(cwd, "symbolic-ref", "HEAD", "refs/heads/feature/work")
    git(cwd, "-c", "user.name=Bridge Trial", "-c", "user.email=bridge@example.invalid",
        "commit", "--allow-empty", "-m", "Job commit")
    git(cwd, "remote", "add", "origin", bare)
    git(cwd, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    path = tmp_path / "registry.sqlite"
    provision_bridge_approver(path)
    store = _store.build_store(tmp_path / "jobs.sqlite")
    return cwd, _registry.Registry(store, path)


def configure(registry, mode, *flags):
    return cli.main([
        "approver-credential", "autonomy", "--registry-db", str(registry.path), "--mode", mode, *flags,
    ])


def channel_for(registry, cwd, job_id, *, network="on"):
    expires = datetime.now(UTC) + timedelta(minutes=5)
    hand = registry.copy_coder_hand(job_id, job_id, cwd, None, expires, network=network)
    assert hand is not None
    return _registry.ApprovalChannel(
        registry, job_id, "revision", "digest", timedelta(minutes=5), 0.01,
        lambda: None, lambda: None, lambda: None, actor="ceo", hand=hand,
    )


def test_ceo_rejection_actor_and_reason_reach_gate(autonomy_registry):
    cwd, registry = autonomy_registry
    assert configure(registry, "supervised") == 0
    channel = channel_for(registry, cwd, "ceo-rejection")
    approval_request = request(cwd, "arbitrary-command")
    ticket, executor = channel._submit(approval_request, "run arbitrary command")
    assert registry.decide(ticket, "rejected", "owner", "explain the risk", ceo=True)
    rejected = registry.inspect(ticket.approval_id)
    assert rejected is not None

    channel._submit = lambda _request, _prompt: (ticket, executor)  # type: ignore[method-assign]

    class DecidedTicketGate:
        async def __call__(self, request):
            with channel.bind(request):
                allowed = await channel.ask("run arbitrary command")
            return ApprovalDecision.allow() if allowed else ApprovalDecision.deny()

    decision = asyncio.run(RejectionReasonGate(DecidedTicketGate())(approval_request))

    assert rejected.actor == "owner"
    assert decision.message == "Rejected by ceo: explain the risk"


def _rejected_decision(channel, approval_request, ticket, executor):
    channel._submit = lambda _request, _prompt: (ticket, executor)  # type: ignore[method-assign]

    class DecidedTicketGate:
        async def __call__(self, request):
            with channel.bind(request):
                allowed = await channel.ask("run arbitrary command")
            return ApprovalDecision.allow() if allowed else ApprovalDecision.deny()

    return asyncio.run(RejectionReasonGate(DecidedTicketGate())(approval_request))


def test_ceo_rejection_with_registry_as_job_store_reaches_worker(
    tmp_path, provision_bridge_approver, monkeypatch,
):
    path = tmp_path / "shared.sqlite"
    provision_bridge_approver(path)
    monkeypatch.setenv("LAZYBRIDGE_STORE_BUSY_TIMEOUT", "0.01")
    registry = _registry.Registry(_store.build_store(path), path)
    channel = _registry.ApprovalChannel(
        registry, "same-store", "revision", "digest", timedelta(minutes=5), 0,
        lambda: None, lambda: None, lambda: None, actor="ceo",
    )
    approval_request = ApprovalRequest(
        provider="codex", kind="tool", name="Bash", arguments={"command": "arbitrary-command"},
    )
    ticket, executor = channel._submit(approval_request, "run arbitrary command")

    assert registry.decide(ticket, "rejected", "owner", "explain the risk", ceo=True)
    decision = _rejected_decision(channel, approval_request, ticket, executor)

    assert decision.message == "Rejected by ceo: explain the risk"


def test_ceo_rejection_shared_registry_reaches_worker_with_different_job_store(
    tmp_path, provision_bridge_approver,
):
    path = tmp_path / "registry.sqlite"
    provision_bridge_approver(path)
    worker = _registry.Registry(_store.build_store(tmp_path / "worker.sqlite"), path)
    decider = _registry.Registry(_store.build_store(tmp_path / "operator.sqlite"), path)
    channel = _registry.ApprovalChannel(
        worker, "different-stores", "revision", "digest", timedelta(minutes=5), 0,
        lambda: None, lambda: None, lambda: None, actor="ceo",
    )
    approval_request = ApprovalRequest(
        provider="codex", kind="tool", name="Bash", arguments={"command": "arbitrary-command"},
    )
    ticket, executor = channel._submit(approval_request, "run arbitrary command")

    operator_ticket = decider.inspect(ticket.approval_id)
    assert operator_ticket is not None
    assert decider.decide(operator_ticket, "rejected", "owner", "explain the risk", ceo=True)
    decision = _rejected_decision(channel, approval_request, ticket, executor)

    assert decision.message == "Rejected by ceo: explain the risk"


@pytest.mark.parametrize("wrapper", ['{}', 'powershell -Command "{}"'])
def test_real_read_only_compound_spends_one_card_per_segment(autonomy_registry, wrapper):
    cwd, registry = autonomy_registry
    assert configure(registry, "supervised") == 0
    channel = channel_for(registry, cwd, "compound-read")
    commands = [
        "git status -sb", "git log -4 --format=%h", "git diff main --check", "git diff --stat main",
    ]
    command = wrapper.format("; ".join(commands))
    decision = channel._submit(request(cwd, command, provider="codex"), command)
    audit = registry.card_audit(_store.read_meta(registry.job_store, channel.job_id) or {})
    assert isinstance(decision, CardApproval), (decision[0].request.payload, audit)
    assert sorted((receipt["command"], receipt["ticket_class"]) for receipt in audit) == sorted(
        (segment, "checks_in_checkout") for segment in commands
    )


def test_git_format_card_requires_a_subcommand_wide_grant(autonomy_registry):
    cwd, registry = autonomy_registry
    assert configure(registry, "supervised") == 0
    channel = channel_for(registry, cwd, "exact-log")
    card = registry.queue.issue_card(
        credential=_credentials.load(registry.path), action_class="checks_in_checkout", tier="routine",
        matcher=CardMatcher(command=("git", "log"), arguments=(), path_prefix=cwd),
        task_id=channel.job_id,
    )
    hand = channel.hand
    assert hand is not None
    channel.hand = replace(hand, policies={cwd: replace(hand.policies[cwd], approval_cards=(card,))})
    assert isinstance(channel._submit(request(cwd, "git log"), "log"), CardApproval)
    command = "git log --format=%h"
    decision = channel._submit(request(cwd, command), command)
    assert isinstance(decision, tuple) and decision[0].status == "pending"


@pytest.mark.parametrize(("command", "hook"), [
    ("git checkout -- tracked.txt", "post-checkout"),
    ("git restore tracked.txt", "post-index-change"),
    ("git restore --staged tracked.txt", "post-index-change"),
    ("git rm --cached tracked.txt", "post-index-change"),
])
def test_checkout_local_card_refuses_git_hooks(autonomy_registry, command, hook):
    cwd, registry = autonomy_registry
    (cwd / "tracked.txt").touch()
    git(cwd, "add", "tracked.txt")
    git(cwd, "commit", "-m", "Track fixture")
    assert configure(registry, "supervised") == 0
    channel = channel_for(registry, cwd, "checkout-hook")
    req = request(cwd, command, provider="codex")
    clean = channel._submit(req, command)
    assert isinstance(clean, CardApproval) and clean.action_class == "checkout_local"

    script = cwd / ".git" / "hooks" / hook
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    decision = channel._submit(req, command)
    assert isinstance(decision, tuple)
    ticket, _ = decision
    assert ticket.status == "pending"
    assert ticket.request.payload["ticket_class"] != "checkout_local"


def test_checkout_local_refuses_configured_git_hooks(autonomy_registry):
    cwd, registry = autonomy_registry
    (cwd / "tracked.txt").touch()
    git(cwd, "add", "tracked.txt")
    assert configure(registry, "supervised") == 0
    channel = channel_for(registry, cwd, "configured-hook")
    git(cwd, "config", "hook.fixture.command", "true")
    git(cwd, "config", "hook.fixture.event", "post-checkout")
    command = "git checkout -- tracked.txt"
    decision = channel._submit(request(cwd, command, provider="codex"), command)
    assert isinstance(decision, tuple) and decision[0].status == "pending"
    assert decision[0].request.payload["ticket_class"] == "unknown"


@pytest.mark.parametrize(("preset", "ticket_class"), [
    ("with-production", "delete_files"),
    ("solo-dev", "package_install"),
])
def test_compound_ticket_preserves_owner_authority(autonomy_registry, preset, ticket_class):
    cwd, registry = autonomy_registry
    (cwd / "build").write_text("tracked", encoding="utf-8")
    git(cwd, "add", "build")
    git(cwd, "commit", "-m", "Add tracked compound victim")
    assert configure(registry, "total", "--preset", preset) == 0
    channel = channel_for(registry, cwd, "compound")
    command = "python -m pip install x; rm -rf build"
    ticket, _ = channel._submit(request(cwd, command), command)
    assert ticket.status == "pending"
    assert ticket.request.payload["ticket_class"] == ticket_class

    if preset == "solo-dev":
        assert configure(registry, "total", "--preset", "with-production") == 0
    with pytest.raises(_registry.OwnerDecisionRequired, match=r"class delete_files"):
        registry.decide(ticket, "approved", "ceo", None, ceo=True)
    assert registry.inspect(ticket.approval_id).status == "pending"


def test_compound_directory_changes_require_literal_checkout_paths(autonomy_registry):
    cwd, registry = autonomy_registry
    (cwd / "sub").mkdir()
    deeper = cwd / "nested" / "deeper"
    (deeper / "child").mkdir(parents=True)
    alias = cwd / "alias"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(deeper)], check=True, capture_output=True)
    else:
        alias.symlink_to(deeper, target_is_directory=True)

    assert configure(registry, "total", "--preset", "solo-dev") == 0
    channel = channel_for(registry, cwd, "compound-cwd")
    status = "cd sub && git status"
    assert isinstance(channel._submit(request(cwd, status), status), CardApproval)

    git(cwd / "sub", "init")
    for command in (
        "cd alias && cd .. && rm -rf -- scratch",
        "cd alias/child && pwd",
        "cd nested/deeper && cd .. && pwd",
        status,
    ):
        ticket, _ = channel._submit(request(cwd, command), command)
        assert ticket.status == "pending", command
        assert ticket.request.payload["arguments"]["command"] == command


def test_mode_switch_revokes_cards_in_existing_hand(autonomy_registry):
    cwd, registry = autonomy_registry
    assert configure(registry, "total", "--preset", "with-production") == 0
    total = channel_for(registry, cwd, "total-job")
    push = request(cwd, "git push origin feature/work", provider="codex")
    merge = request(cwd, "gh pr merge 17 --squash", provider="codex")
    production = request(cwd, "schtasks /Run /TN Daily", provider="codex")
    for req, kind in [(push, "git_push_job_branch"), (merge, "gh_pr_merge")]:
        decision = total._submit(req, "Approve?")
        assert isinstance(decision, CardApproval)
        assert decision.actor == "ceo"
        assert decision.action_class == kind
    receipt = registry.card_audit(_store.read_meta(registry.job_store, total.job_id))[-1]
    assert receipt["mode"] == "total" and receipt["ticket_class"] == "gh_pr_merge"
    assert receipt["reason"] == "Matched an owner card for gh_pr_merge in the with-production preset"

    held, _ = total._submit(production, "Approve?")
    assert held.status == "pending"
    assert held.request.payload["ticket_class"] == "production_task"
    edit = ApprovalRequest(
        provider="claude-code", kind="tool", name="Write", cwd=str(cwd), raw={},
        arguments={"file_path": str(cwd / "production" / "settings.yml"), "content": "example"},
    )
    held, _ = total._submit(edit, "Approve?")
    assert held.status == "pending"
    assert held.request.payload["ticket_class"] == "production_task"
    push_default = request(cwd, "git push origin trunk")
    held, _ = total._submit(push_default, "Approve?")
    assert held.status == "pending"
    assert held.request.payload["ticket_class"] == "push_default_branch"

    assert configure(registry, "supervised") == 0
    held, _ = total._submit(merge, "Approve?")
    assert held.status == "pending"
    supervised = channel_for(registry, cwd, "supervised-job")
    assert isinstance(supervised._submit(push, "Approve?"), CardApproval)
    held, _ = supervised._submit(merge, "Approve?")
    assert held.status == "pending"

    assert configure(registry, "total") == 0
    held, _ = total._submit(merge, "Approve?")
    assert held.status == "pending"
    assert isinstance(channel_for(registry, cwd, "next-total-job")._submit(merge, "Approve?"), CardApproval)


@pytest.fixture
def old_definitions():
    """The ticket classes before checks_in_checkout: reads were workspace_tools."""
    monkeypatch = pytest.MonkeyPatch()
    commands = dict(_coder_actions.TICKET_COMMANDS)
    del commands["checks_in_checkout"]
    commands["workspace_tools"] = tuple(command for command in _coder_actions.COMMANDS if command[0] not in {
        "gh", "python"} and command not in {("git", "add"), ("git", "commit"), ("rm",), ("remove-item",)})
    delegated = {
        (mode, preset): _coder.delegated_classes(mode, preset) - {"checks_in_checkout"}
        for mode in _coder.MODES for preset in ("solo-dev", "with-production")
    }
    monkeypatch.setattr(_coder_actions, "TICKET_COMMANDS", commands)
    monkeypatch.setattr(_coder, "delegated_classes", lambda mode, preset: delegated[mode, preset])
    yield monkeypatch.undo
    monkeypatch.undo()


def card_classes(registry):
    return {card.action_class for card in _coder.show(registry.path).cards}


def test_configure_reissues_hand_from_old_definitions(autonomy_registry, old_definitions):
    cwd, registry = autonomy_registry
    assert configure(registry, "supervised") == 0
    stale = _coder.show(registry.path).cards
    assert "checks_in_checkout" not in card_classes(registry)
    old_definitions()

    assert configure(registry, "supervised") == 0
    assert "checks_in_checkout" in card_classes(registry)
    assert not {card.card_id for card in stale} & {card.card_id for card in _coder.show(registry.path).cards}
    command = "python -m pytest -q"
    decision = channel_for(registry, cwd, "refreshed")._submit(request(cwd, command), command)
    assert isinstance(decision, CardApproval) and decision.action_class == "checks_in_checkout"


def test_total_hand_keeps_read_approval_after_reclassification(autonomy_registry, old_definitions):
    cwd, registry = autonomy_registry
    command = "git status --short"
    assert configure(registry, "total") == 0
    old_definitions()
    held, _ = channel_for(registry, cwd, "stale")._submit(request(cwd, command), command)
    assert held.status == "pending" and held.request.payload["ticket_class"] == "checks_in_checkout"

    assert configure(registry, "total") == 0
    decision = channel_for(registry, cwd, "refreshed")._submit(request(cwd, command), command)
    assert isinstance(decision, CardApproval) and decision.action_class == "checks_in_checkout"


def test_configure_with_same_definitions_keeps_the_hand(autonomy_registry):
    _, registry = autonomy_registry
    assert configure(registry, "supervised") == 0
    original = _coder.show(registry.path)
    assert configure(registry, "supervised") == 0
    assert _coder.show(registry.path) == original


def test_total_cards_respect_native_and_command_scope(autonomy_registry):
    cwd, registry = autonomy_registry
    assert configure(registry, "total", "--preset", "solo-dev") == 0
    local = channel_for(registry, cwd, "local", network="off")
    networked = channel_for(registry, cwd, "networked")
    for channel, command in [
        (local, "git push origin feature/work"),
        (networked, "git push origin feature/work --force"),
        (networked, "git push origin other/branch"),
        (networked, "gh pr merge 17 --repo other/repo"),
        (networked, "gh pr merge 17 --delete-branch"),
        (networked, "gh issue comment 17 --body hello"),
        (networked, "python -m pytest ../outside"),
        (networked, "rm -rf ../outside"),
        (networked, "lazytools-code-bridge approver-credential autonomy --mode total"),
    ]:
        ticket, _ = channel._submit(request(cwd, command), command)
        assert ticket.status == "pending"


@pytest.fixture
def checks_channel(autonomy_registry, tmp_path):
    cwd, registry = autonomy_registry
    (cwd / "src").mkdir()
    (cwd / "src" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (cwd / "tests").mkdir()
    (cwd / "tests" / "test_mod.py").write_text("def test_value():\n    pass\n", encoding="utf-8")
    temp = tmp_path / "job-temp"
    temp.mkdir()
    assert configure(registry, "supervised") == 0
    expires = datetime.now(UTC) + timedelta(minutes=5)
    hand = registry.copy_coder_hand("checks", "checks", cwd, temp, expires, network="on")
    assert hand is not None
    channel = _registry.ApprovalChannel(
        registry, "checks", "revision", "digest", timedelta(minutes=5), 0.01,
        lambda: None, lambda: None, lambda: None, actor="ceo", hand=hand,
    )
    return cwd, temp, channel


def test_supervised_cards_approve_checks_in_the_checkout(checks_channel):
    cwd, temp, channel = checks_channel
    (temp / "scratch.txt").write_text("x", encoding="utf-8")
    (temp / "build").mkdir()
    (temp / "build" / "out.log").write_text("x", encoding="utf-8")
    commands = [
        "git status --short", "git log --oneline -5", "git diff --stat", "git show --stat HEAD",
        "git branch --list", "git grep -n VALUE -- src", "grep -n VALUE src/mod.py", "sed -n 1p src/mod.py",
        "cat src/mod.py", "ls -la src", "head -n 5 src/mod.py", "tail -n 5 src/mod.py",
        "find src -name mod.py", "wc -l src/mod.py",
        "python -m pytest -q tests/test_mod.py", "python -m ruff check src", "python -m mypy src",
        "python -m pytest -q tests 2>&1",
        "git log --oneline -3 > log.txt",
        "git diff --stat > /dev/null",
        f"rm {(temp / 'scratch.txt').as_posix()}",
        f"rm -rf {(temp / 'build').as_posix()}",
    ]
    for command in commands:
        decision = channel._submit(request(cwd, command), command)
        assert isinstance(decision, CardApproval), command
        assert decision.action_class == "checks_in_checkout", command
    temp_cwd = channel._submit(request(temp, "ls -la"), "ls")
    assert isinstance(temp_cwd, CardApproval)


@pytest.mark.parametrize("separator", ["\\", "\\\\", "/", "//"])
def test_windows_shell_wrapper_separators(tmp_path, separator):
    script = 'git add -- loadkit/mcp_lcm.py tests/test_mcp_lcm.py; git commit -m "Add least common multiple helper"'
    executables = [
        ('C:/WINDOWS/System32/WindowsPowerShell/v1.0/powershell.exe', "powershell"),
        ('C:/Program Files/PowerShell/7/pwsh.exe', "powershell"),
        ('C:/Windows/System32/cmd.exe', "cmd"),
    ]
    for path, shell in executables:
        launcher = f'"{path.replace("/", separator)}"'
        option = "-Command" if shell == "powershell" else "/c"
        command = f"{launcher} {option} '{script}'"
        single = f'{launcher} {option} "git status --short"'
        assert _coder_actions._unwrap(single, powershell=True) == ("git status --short", shell)
        assert _coder_actions.ticket_class(single, powershell=True) == "checks_in_checkout"
        segments = _coder_actions.compound_requests(request(tmp_path, command, provider="codex"), tmp_path)
        if shell == "cmd":
            assert _coder_actions._unwrap(command, powershell=True) is None
            assert segments is None
        else:
            assert _coder_actions._unwrap(command, powershell=True) == (script, shell)
            assert segments is not None
            assert [segment.arguments["command"] for segment in segments] == [
                "git add -- loadkit/mcp_lcm.py tests/test_mcp_lcm.py",
                'git commit -m "Add least common multiple helper"',
            ]
            assert all(segment.cwd == str(tmp_path) for segment in segments)


@pytest.mark.parametrize(("tail", "kind"), [
    ('git commit -m "Apply review fixes"', "git_local"),
    ("git push origin main", "push_default_branch"),
])
def test_powershell_exit_check_between_routine_segments(checks_channel, tail, kind):
    cwd, _, channel = checks_channel
    command = (
        "powershell.exe -Command 'git add -- src/mod.py tests/test_mod.py\n"
        "IF ( $lastexitcode -NE 0 ) { EXIT $LastExitCode }\n"
        f"{tail}'"
    )

    decision = channel._submit(request(cwd, command, provider="codex"), command)

    if isinstance(decision, CardApproval):
        assert decision.action_class == kind
    else:
        assert decision[0].request.payload["ticket_class"] == kind


@pytest.mark.parametrize("separator", ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
@pytest.mark.parametrize("wrapper", ["{}", "powershell.exe -Command '{}'"])
def test_powershell_vertical_space_does_not_split_routine_commands(checks_channel, separator, wrapper):
    cwd, _, channel = checks_channel
    command = wrapper.format(f'git add -- src/mod.py{separator}git commit -m "Apply review fixes"')
    decision = channel._submit(request(cwd, command, provider="codex"), command)
    assert decision[0].request.payload["ticket_class"] == "unknown"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("guards", [0, 1, 2])
def test_powershell_routine_commands_with_exit_guards(checks_channel, newline, guards):
    cwd, _, channel = checks_channel
    lines = ["git add -- src/mod.py", *["if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }"] * guards,
             'git commit -m "Apply review fixes"']
    command = f"powershell.exe -Command '{newline.join(lines)}'"
    assert isinstance(channel._submit(request(cwd, command, provider="codex"), command), CardApproval)


@pytest.mark.parametrize("guard", [
    "if ($LASTEXITCODE -ne 0) { Write-Error failed; exit $LASTEXITCODE }",
    "if ($LASTEXITCODE -ne 0) { exit 1 }",
])
def test_powershell_exit_check_rejects_other_if_bodies(checks_channel, guard):
    cwd, _, channel = checks_channel
    command = (
        "powershell.exe -Command 'git add -- src/mod.py\n"
        f"{guard}\n"
        "git commit -m \"Apply review fixes\"'"
    )

    decision = channel._submit(request(cwd, command, provider="codex"), command)

    assert isinstance(decision, tuple)
    assert decision[0].request.payload["ticket_class"] == "unknown"


def test_powershell_exit_check_does_not_make_git_add_all_routine(checks_channel):
    cwd, _, channel = checks_channel
    command = (
        "powershell.exe -Command 'git add -A\n"
        "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
        "git commit -m \"Apply review fixes\"'"
    )

    decision = channel._submit(request(cwd, command, provider="codex"), command)

    assert isinstance(decision, tuple)


def test_doubled_shell_paths_keep_unsafe_payloads_refused(tmp_path):
    ps = r'"C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Command'
    cmd = r'"C:\\Windows\\System32\\cmd.exe" /c'
    for command in (
        f"{ps} 'pwsh -Command git status; git status'",
        f'{cmd} "git commit -m \'message\'"',
        f"{ps} \"git status \\'escaped\"",
        f"{ps} 'git status \\\"escaped'",
        r'"C:\\Windows\\System32\\other.exe" -Command "git status; git status"',
    ):
        assert _coder_actions.compound_requests(request(tmp_path, command, provider="codex"), tmp_path) is None
        assert _coder_actions._args(command, powershell=True) is None


def test_windows_shell_wrappers_use_the_direct_cards(checks_channel):
    cwd, _, channel = checks_channel
    git(cwd, "update-ref", "refs/remotes/origin/main", "HEAD")
    powershell = r'"C:\WINDOWS\System32\WindowsPowerShell\v1.0\powershell.exe" -Command'
    cases = [
        (powershell, "git add -- src/mod.py", "git_local"),
        (powershell, "git merge origin/main", "git_local"),
        (powershell, 'git commit -m "Record changes"', "git_local"),
        ("pwsh -NoProfile -Command", "python -m pytest -q tests/test_mod.py > out.log", "checks_in_checkout"),
        ("pwsh -Command", "git push origin feature/work", "git_push_job_branch"),
        ("powershell.exe -Command", "gh pr create --fill --head feature/work", "gh_pr_create"),
        ("cmd.exe /c", "git status --short", "checks_in_checkout"),
    ]
    compound = channel._submit(request(cwd, "pwsh -Command 'git status; git status'", provider="codex"), "status")
    assert isinstance(compound, CardApproval)
    for launcher, command, kind in cases:
        wrapped = f'{launcher} "{command}"' if launcher == "cmd.exe /c" else f"{launcher} '{command}'"
        for text in (command, wrapped):
            decision = channel._submit(request(cwd, text, provider="codex"), text)
            assert isinstance(decision, CardApproval), text
            assert decision.action_class == kind


def test_windows_shell_wrappers_keep_unsafe_commands_pending(checks_channel):
    cwd, temp, channel = checks_channel
    (cwd / "git.cmd").write_text("@exit /b 1\n", encoding="utf-8")
    outside_redirects = [
        "powershell.exe -Command 'python -m pytest -q > ../outside.log'",
        f"pwsh -Command 'python -m pytest -q > {(temp / 'out.log').as_posix()}'",
    ]
    commands = [
        "powershell.exe -Command 'git add -- ../outside.txt'",
        "pwsh -Command 'powershell.exe -Command git status'",
        'powershell.exe -Command "cmd.exe /c git add -- src/mod.py"',
        "cmd.exe /c 'git status | arbitrary-command'",
        "pwsh -Command 'git status' > out.log",
        "pwsh -File git status",
        "pwsh -Command 'git push origin other/branch'",
        "pwsh -Command 'gh pr create --fill --head other/branch'",
        'cmd.exe /c "git status"',
        'cmd.exe /c "git add -- %TARGET%"',
    ]
    for command in [*commands, *outside_redirects]:
        decision = channel._submit(request(cwd, command, provider="codex"), command)
        assert isinstance(decision, tuple) and decision[0].status == "pending", command
        if command in outside_redirects:
            assert decision[0].request.payload["ticket_class"] == "unknown", command


def test_merge_card_rejects_hooks_and_merge_drivers(checks_channel):
    cwd, _, channel = checks_channel
    git(cwd, "update-ref", "refs/remotes/origin/main", "HEAD")
    command = "powershell.exe -Command 'git merge origin/main'"
    req = request(cwd, command, provider="codex")
    hook = cwd / ".git" / "hooks" / "post-merge"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    assert channel._submit(req, command)[0].status == "pending"
    hook.unlink()
    git(cwd, "config", "merge.custom.driver", "external-merge")
    assert channel._submit(req, command)[0].status == "pending"
    git(cwd, "config", "--unset", "merge.custom.driver")


@pytest.mark.parametrize("key", ["pull.twohead", "pull.octopus"])
def test_merge_card_rejects_a_configured_default_strategy(checks_channel, key):
    """Review P1 on #452: a configured default strategy can run an external git-merge-<name> program."""
    cwd, _, channel = checks_channel
    git(cwd, "update-ref", "refs/remotes/origin/main", "HEAD")
    command = "powershell.exe -Command 'git merge origin/main'"
    git(cwd, "config", key, "custom")
    assert channel._submit(request(cwd, command, provider="codex"), command)[0].status == "pending"


def test_merge_card_checks_the_job_branch_and_changed_paths(checks_channel):
    cwd, _, channel = checks_channel
    git(cwd, "checkout", "-b", "incoming")
    # Use LF so the later text attribute leaves the tracked file clean on Windows.
    (cwd / "src" / "incoming.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
    git(cwd, "add", "--", "src/incoming.py")
    git(cwd, "-c", "user.name=Bridge Trial", "-c", "user.email=bridge@example.invalid", "commit", "-m", "Incoming change")
    git(cwd, "update-ref", "refs/remotes/origin/main", "HEAD")
    command = "powershell.exe -Command 'git merge origin/main'"
    req = request(cwd, command, provider="codex")
    assert channel._submit(req, command)[0].status == "pending"

    git(cwd, "checkout", "feature/work")
    assert isinstance(channel._submit(req, command), CardApproval)
    git(cwd, "checkout", "incoming")
    (cwd / ".gitattributes").write_text("*.py text\n", encoding="utf-8")
    git(cwd, "add", "--", ".gitattributes")
    git(cwd, "-c", "user.name=Bridge Trial", "-c", "user.email=bridge@example.invalid", "commit", "-m", "Change attributes")
    git(cwd, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(cwd, "checkout", "feature/work")
    assert channel._submit(req, command)[0].status == "pending"


def test_checks_outside_the_class_stay_pending(checks_channel, tmp_path):
    cwd, temp, channel = checks_channel
    git(cwd, "add", "src/mod.py")
    git(cwd, "-c", "user.name=Bridge Trial", "-c", "user.email=bridge@example.invalid",
        "commit", "-m", "Track deletion fixture")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.txt").write_text("x", encoding="utf-8")
    commands = {
        "git status > ../status.txt": "checks_in_checkout",
        f"python -m pytest -q > {(outside / 'out.txt').as_posix()}": "checks_in_checkout",
        f"cat src/mod.py > {(temp / 'copy.txt').as_posix()}": "checks_in_checkout",
        "git fetch origin": "network_other",
        "git ls-remote origin": "network_other",
        "curl -q https://example.com/": "network_other",
        "gh pr view 17": "network_other",
        "rm src/mod.py": "delete_files",
        f"rm {(outside / 'notes.txt').as_posix()}": "delete_files",
        f"rm {(temp / 'missing').as_posix()} src/mod.py": "delete_files",
        "arbitrary-command --help": "unknown",
        "python -c \"import os; os.remove('src/mod.py')\"": "unknown",
        "python -m pip install example": "package_install",
        "sed -n 1w src/mod.py": "checks_in_checkout",
        "sed 1p src/mod.py": "checks_in_checkout",
        "git status; rm -rf src": "delete_files",
    }
    for command, kind in commands.items():
        decision = channel._submit(request(cwd, command), command)
        assert isinstance(decision, tuple) and decision[0].status == "pending", command
        assert decision[0].request.payload["ticket_class"] == kind, command


def test_redirects_into_production_paths_stay_with_the_owner(autonomy_registry):
    cwd, registry = autonomy_registry
    (cwd / "input.txt").write_text("x", encoding="utf-8")
    (cwd / "prod").mkdir()
    assert configure(registry, "total", "--preset", "with-production") == 0
    channel = channel_for(registry, cwd, "prod-redirect")
    for command in ("cat input.txt > prod/config.txt", "python -m pytest -q > prod/x.log"):
        held = channel._submit(request(cwd, command), command)
        assert isinstance(held, tuple) and held[0].status == "pending", command
        assert held[0].request.payload["ticket_class"] == "production_task", command
    command = "python -m pytest -q > out.log"
    decision = channel._submit(request(cwd, command), command)
    assert isinstance(decision, CardApproval) and decision.action_class == "checks_in_checkout"


def test_checks_card_refuses_production_write_targets(checks_channel):
    cwd, temp, _ = checks_channel
    workspace = _coder_actions.Workspace.capture(cwd, temp, autonomy=True)
    for command in ("python -m pytest -q > prod/x.log", "cat src/mod.py > production.txt"):
        assert workspace.action(request(cwd, command), ticket_kind="checks_in_checkout") is None, command
    assert workspace.action(request(cwd, "python -m pytest -q > out.log"), ticket_kind="checks_in_checkout")


def test_pr_create_card_requires_an_explicit_job_head(autonomy_registry):
    cwd, registry = autonomy_registry
    git(cwd, "-c", "user.name=Bridge Trial", "-c", "user.email=bridge@example.invalid",
        "commit", "--allow-empty", "-m", "Unpushed job commit")
    hook = cwd / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    assert configure(registry, "supervised") == 0
    channel = channel_for(registry, cwd, "create-pr")

    for command in ("git push origin feature/work", "gh pr create --fill", "gh pr create --fill --head other/work"):
        decision = channel._submit(request(cwd, command), command)
        assert isinstance(decision, tuple) and decision[0].status == "pending", command
    for head in ("--head feature/work", "--head=feature/work", "-H feature/work"):
        command = f"gh pr create --fill {head}"
        assert isinstance(channel._submit(request(cwd, command), command), CardApproval)


@pytest.mark.parametrize(("variable", "target"), [
    ("GH_REPO", "other/repo"),
    ("GH_REPO", "github.example.com/example/autonomy"),
    ("GH_HOST", "github.example.com"),
])
def test_github_cards_refuse_conflicting_environment(autonomy_registry, monkeypatch, variable, target):
    cwd, registry = autonomy_registry
    assert configure(registry, "total") == 0
    channel = channel_for(registry, cwd, "github-env")
    monkeypatch.setenv(variable, target)

    for command in ("gh pr merge 17 --squash", "gh pr create --fill --head feature/work", "gh pr view 17"):
        decision = channel._submit(request(cwd, command, provider="codex"), command)
        assert isinstance(decision, tuple) and decision[0].status == "pending", command


def test_github_cards_check_repo_flags_and_allow_matching_overrides(autonomy_registry, monkeypatch):
    cwd, registry = autonomy_registry
    assert configure(registry, "total") == 0
    channel = channel_for(registry, cwd, "github-repo")
    monkeypatch.setenv("GH_HOST", "github.com")
    monkeypatch.setenv("GH_REPO", "example/autonomy")

    for override in ("--repo other/repo", "-R other/repo", "-R=other/repo", "--repo=github.example.com/example/autonomy"):
        command = f"gh run list {override}"
        decision = channel._submit(request(cwd, command), command)
        assert isinstance(decision, tuple) and decision[0].status == "pending", command
    for command in ("gh pr merge 17 --squash", "gh pr view 17 --repo example/autonomy"):
        assert isinstance(channel._submit(request(cwd, command), command), CardApproval), command

    monkeypatch.delenv("GH_HOST")
    monkeypatch.setenv("GH_REPO", "github.com/example/autonomy")
    command = "gh.exe run list -R GitHub.com/Example/Autonomy"
    assert isinstance(channel._submit(request(cwd, command), command), CardApproval)


@pytest.mark.parametrize("destination", ["refs/heads/main", "refs/heads/trunk", "refs/tags/release"])
def test_push_card_checks_the_ref_git_would_update(autonomy_registry, destination):
    cwd, registry = autonomy_registry
    assert configure(registry, "supervised") == 0
    channel = channel_for(registry, cwd, "push-mapping")
    command = "git push origin feature/work"
    assert isinstance(channel._submit(request(cwd, command), command), CardApproval)

    git(cwd, "config", "remote.origin.push", f"refs/heads/feature/work:{destination}")
    decision = channel._submit(request(cwd, command), command)
    assert isinstance(decision, tuple) and decision[0].status == "pending"
    git(cwd, "config", "--unset", "remote.origin.push")
    assert isinstance(channel._submit(request(cwd, command), command), CardApproval)


SSH_SHIM = """\
import subprocess, sys
with open(sys.argv[1], "a", encoding="utf-8") as log:
    log.write(sys.argv[-1] + "\\n")
service, _, path = sys.argv[-1].partition(" ")
sys.exit(subprocess.run(["git", service.removeprefix("git-"), sys.argv[2] + "/" + path.strip("'")]).returncode)
"""


def test_job_authority_is_checked_before_any_network_probe(autonomy_registry, tmp_path, monkeypatch):
    cwd, registry = autonomy_registry
    remotes = (tmp_path / "remotes").as_posix()
    shim, log = tmp_path / "ssh_shim.py", tmp_path / "ssh.log"
    shim.write_text(SSH_SHIM, encoding="utf-8")
    monkeypatch.setenv("GIT_SSH_VARIANT", "simple")
    monkeypatch.setenv("GIT_SSH_COMMAND", f'"{Path(sys.executable).as_posix()}" "{shim.as_posix()}" "{log.as_posix()}" "{remotes}"')
    monkeypatch.setattr(_coder_actions, "_GITHUB_REMOTE", re.compile(r"shim:([\w.-]+/[\w.-]+)"))
    git(cwd, "remote", "set-url", "origin", "shim:example/autonomy.git")
    gh_probes = []
    monkeypatch.setattr(_coder_actions, "_gh_default_repo", lambda path: gh_probes.append(path))
    assert configure(registry, "supervised") == 0
    push = "git push origin feature/work"

    offline = channel_for(registry, cwd, "offline", network="off")
    for command in (push, "gh pr create --fill --head feature/work"):
        decision = offline._submit(request(cwd, command), command)
        assert isinstance(decision, tuple) and decision[0].status == "pending", command
    assert not log.exists() and not gh_probes

    online = channel_for(registry, cwd, "online")
    assert isinstance(online._submit(request(cwd, push), push), CardApproval)
    assert "git-receive-pack 'example/autonomy.git'" in log.read_text(encoding="utf-8")


def test_github_cards_check_the_default_repository(autonomy_registry, monkeypatch):
    cwd, registry = autonomy_registry
    assert configure(registry, "total") == 0
    channel = channel_for(registry, cwd, "gh-default")
    command = "gh pr merge 17 --squash"

    def pending():
        decision = channel._submit(request(cwd, command), command)
        return isinstance(decision, tuple) and decision[0].status == "pending"

    git(cwd, "remote", "add", "upstream", "https://github.com/another/production.git")
    assert pending()  # gh would choose between two remotes
    git(cwd, "config", "remote.upstream.gh-resolved", "base")
    assert pending()
    git(cwd, "config", "--unset", "remote.upstream.gh-resolved")
    git(cwd, "config", "remote.origin.gh-resolved", "base")
    assert isinstance(channel._submit(request(cwd, command), command), CardApproval)

    monkeypatch.setattr(_coder_actions.shutil, "which", lambda _name: None)
    assert pending()


def test_solo_total_accepts_scoped_commands_outside_supervised_classes(autonomy_registry):
    cwd, registry = autonomy_registry
    assert configure(registry, "total", "--preset", "solo-dev") == 0
    (cwd / "old.txt").touch()
    total = channel_for(registry, cwd, "solo-job")
    commands = {
            "rm -- old.txt": "checkout_local",
        "python -I -m pip install --isolated --no-cache-dir --only-binary=:all: --target deps example==1.0":
            "package_install",
        "git ls-remote origin": "network_other",
        "gh pr create --fill --head feature/work": "gh_pr_create",
    }
    if os.name == "nt":
        commands["schtasks /Run /TN Daily"] = "production_task"
    for command, kind in commands.items():
        decision = total._submit(request(cwd, command, provider="codex"), command)
        assert isinstance(decision, CardApproval), command
        assert decision.action_class == kind


@pytest.fixture
def autonomy_db(tmp_path):
    """A real SQLite Store shaped like one day of bridge job history."""
    path = tmp_path / "code-bridge.sqlite"
    store = _store.build_store(path)
    registry = _store.build_job_registry(store)
    stamp = datetime(2026, 11, 10, 12, tzinfo=UTC).timestamp()
    for job_id, status in (("auto-1", "done"), ("auto-2", "failed"), ("helped", "done")):
        registry.write(job_id, "fixture task", tool_name="codex", status=status)
        _store.write_meta(store, job_id, {"job_id": job_id, "created_at": stamp - 60, "updated_at": stamp})
    _store.record_intervention(store, "helped", "resync", "provider recovered")
    _store.record_intervention(store, "helped", "apply")
    registry.write("running", "not finished", tool_name="codex", status="running")
    _store.write_meta(store, "running", {"job_id": "running", "updated_at": stamp})
    return path


def test_autonomy_sample_day_matches_hand_count(autonomy_db, capsys):
    assert cli.main(
        ["autonomy", "--since", "2026-11-10", "--until", "2026-11-11", "--json", "--db", str(autonomy_db)]
    ) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == {
        "since": "2026-11-10",
        "until": "2026-11-11",
        "finished_jobs": 3,
        "autonomous_jobs": 2,
        "autonomy_percent": pytest.approx(66.6666666667),
        "target_percent": 90.0,
        "target_met": False,
        "intervention_causes": {"apply": 1, "resync": 1},
        "card_approvals_by_class": {},
    }


def test_autonomy_week_and_human_output(autonomy_db, capsys):
    assert cli.main(["autonomy", "--week", "2026-W46", "--db", str(autonomy_db)]) == 0
    output = capsys.readouterr().out
    assert "Autonomy: 2/3 finished jobs (66.7%); target 90.0%" in output
    assert "apply: 1" in output
    assert "resync: 1" in output
    assert "Card approvals by class:" in output


def test_autonomy_report_counts_only_spent_cards_in_utc_range(autonomy_registry, capsys):
    cwd, registry = autonomy_registry
    assert configure(registry, "total", "--preset", "with-production") == 0
    channel = channel_for(registry, cwd, "active")
    _store.build_job_registry(registry.job_store).write("active", "Test autonomy", tool_name="codex", status="running")
    for command in ("git push origin feature/work", "gh pr merge 17 --squash", "gh pr merge 19 --merge"):
        assert isinstance(channel._submit(request(cwd, command), command), CardApproval)
    ticket, _ = channel._submit(request(cwd, "schtasks /Run /TN Daily"), "Approve?")
    assert ticket.status == "pending"
    capsys.readouterr()

    today = datetime.now(UTC).date()
    db = registry.path.with_name("jobs.sqlite")
    for since, until, expected in [
        (today - timedelta(days=1), today, {}),
        (today, today + timedelta(days=1), {"gh_pr_merge": 2, "git_push_job_branch": 1}),
    ]:
        assert cli.main([
            "autonomy", "--since", since.isoformat(), "--until", until.isoformat(), "--json", "--db", str(db),
        ]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["card_approvals_by_class"] == expected
        assert report["finished_jobs"] == 0


def test_manual_approval_records_reason(tmp_path):
    db = tmp_path / "bridge.sqlite"
    store = _store.build_store(db)
    _store.write_meta(store, "job-1", {"job_id": "job-1"})
    ticket = _store.build_approval_queue(store).create_ticket(task_id="job-1", prompt="approve?")
    assert cli.main(["approve", ticket.approval_id, "--reason", "reviewed", "--db", str(db)]) == 0
    assert _store.read_meta(store, "job-1")["manual_interventions"][0]["reason"] == "reviewed"


def test_approval_for_non_bridge_task_does_not_create_meta(tmp_path):
    db = tmp_path / "bridge.sqlite"
    store = _store.build_store(db)
    ticket = _store.build_approval_queue(store).create_ticket(task_id="foreign-task", prompt="approve?")
    assert cli.main(["approve", ticket.approval_id, "--db", str(db)]) == 0
    assert _store.read_meta(store, "foreign-task") is None


def test_intervention_record_failure_only_warns(monkeypatch, capsys):
    def fail(*_args, **_kwargs):
        raise RuntimeError("busy")

    monkeypatch.setattr(_store, "record_intervention", fail)
    cli._record_intervention(object(), "job-1", "apply")
    assert "warning: action succeeded" in capsys.readouterr().err


def test_stale_meta_writer_preserves_concurrent_intervention(tmp_path):
    store = _store.build_store(tmp_path / "bridge.sqlite")
    _store.write_meta(store, "job-1", {"job_id": "job-1", "status_detail": "old"})
    stale = _store.read_meta(store, "job-1")
    _store.record_intervention(store, "job-1", "apply")
    stale["status_detail"] = "new"
    _store.write_meta(store, "job-1", stale)

    meta = _store.read_meta(store, "job-1")
    assert meta["status_detail"] == "new"
    assert [item["kind"] for item in meta["manual_interventions"]] == ["apply"]


def test_report_uses_stable_completion_time_after_later_metadata_update(tmp_path, capsys):
    db = tmp_path / "bridge.sqlite"
    store = _store.build_store(db)
    registry = _store.build_job_registry(store)
    completed = datetime(2026, 11, 10, 23, tzinfo=UTC).timestamp()
    registry.write("job-1", "task", tool_name="codex", status="done")
    _store.write_meta(store, "job-1", {
        "job_id": "job-1", "completed_at": completed,
        "updated_at": datetime(2026, 11, 12, tzinfo=UTC).timestamp(),
    })

    assert cli.main([
        "autonomy", "--since", "2026-11-10", "--until", "2026-11-11",
        "--json", "--db", str(db),
    ]) == 0
    assert json.loads(capsys.readouterr().out)["finished_jobs"] == 1


def test_relaunch_marks_recent_matching_failed_job(tmp_path):
    store = _store.build_store(tmp_path / "bridge.sqlite")
    registry = _store.build_job_registry(store)
    now = datetime(2026, 11, 10, 12, tzinfo=UTC).timestamp()
    registry.write("old", "same brief", tool_name="codex", status="failed")
    _store.write_meta(store, "old", {
        "job_id": "old", "cwd": "/repo", "completed_at": now - 60,
        "brief_hash": _store.brief_hash("same brief"),
    })

    assert _store.record_relaunch(store, "new", "same brief", "/repo", now=now) == "old"
    assert _store.read_meta(store, "old")["manual_interventions"][0]["kind"] == "relaunch"


def test_relaunch_ignores_old_or_different_jobs(tmp_path):
    store = _store.build_store(tmp_path / "bridge.sqlite")
    registry = _store.build_job_registry(store)
    now = datetime(2026, 11, 10, 12, tzinfo=UTC).timestamp()
    registry.write("old", "same brief", tool_name="codex", status="failed")
    _store.write_meta(store, "old", {"job_id": "old", "cwd": "/repo", "completed_at": now - 86401})
    assert _store.record_relaunch(store, "new", "same brief", "/repo", now=now) is None
    assert not _store.read_meta(store, "old").get("manual_interventions")


@pytest.mark.parametrize("guard", [
    "if ($LA\u017fTEXITCODE -ne 0) { exit $LASTEXITCODE }",
    "if ($LASTEXITCODE -ne 0) { ex\u0131t $LASTEXITCODE }",
])
def test_powershell_exit_check_rejects_unicode_case_folding_lookalikes(tmp_path, guard):
    # PowerShell reads these as different tokens, so the line is not the guard and must not be dropped.
    command = f"powershell.exe -Command 'git add -- src/a.py\n{guard}\ngit commit -m \"m\"'"
    assert _coder_actions.compound_requests(request(tmp_path, command, provider="codex"), tmp_path) is None
