"""Exercise the real queue, card lifecycle and writer approval callbacks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from lazybridge import Envelope
from lazybridge.engines.coding import ApprovalRequest
from lazybridge.ext.approval import DEFAULT_PREFIX, ApprovalQueue, ApprovalTicket, CardApproval

import _code_bridge_fakes as fakes
from lazytools.code_bridge import (
    _approvals,
    _coder_actions,
    _credentials,
    _jobs,
    _lockfile,
    _registry,
    _store,
    _tempdir,
    cli,
)
from test_code_bridge import _run_in_thread, _wait_for_one_ticket
from test_code_bridge_continuations import git


def request(cwd, command, *, provider="claude-code", **raw):
    native = provider == "codex"
    return ApprovalRequest(
        provider=provider, kind="command" if native else "tool", name="codex-shell" if native else "Bash",
        arguments={"command": command}, cwd=str(cwd), raw={"command": command, **raw},
    )


@pytest.fixture
def writer(tmp_path, monkeypatch, provision_bridge_approver):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.name", "Bridge Trial")
    git(repo, "config", "user.email", "bridge@example.invalid")
    (repo / "old.txt").write_text("baseline", encoding="utf-8")
    git(repo, "add", "--", "old.txt")
    git(repo, "commit", "-m", "Initial fixture")
    db = tmp_path / "jobs.sqlite"
    registry_db = tmp_path / "isolated.sqlite"
    flags = ["--db", str(db), "--registry-db", str(registry_db)]
    provision_bridge_approver(registry_db)
    assert cli.main(["approver-credential", "provision-coder", *flags]) == 0
    assert cli.main(["approver-credential", "provision-coder", *flags]) == 0
    fakes.install(monkeypatch)
    monkeypatch.setattr(_tempdir, "os_temp_bases", lambda: [tmp_path / "scratch-base"])
    monkeypatch.setattr(_jobs, "ticket_ttl", lambda: timedelta(milliseconds=10))
    monkeypatch.setattr(_jobs, "poll_seconds", lambda: 0.005)
    return repo, db, registry_db, flags


def run(writer, monkeypatch, turn, *, engine="claude", network=None, profile="default", strict=True):
    repo, db, registry_db, _ = writer
    monkeypatch.setattr(_jobs, "_run_agent", turn)
    return _jobs.run_job(
        engine_name=engine, cwd=str(repo), root=str(repo.parent), task="Exercise the coder hand",
        db_path=db, registry_db=registry_db, timeout=30, network=network, profile=profile, strict=strict,
    )


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_rejected_ticket_reason_reaches_fake_agent(writer, monkeypatch, engine):
    repo, db, registry_db, _ = writer
    if engine == "codex":
        worktree = repo.parent / "reason-worktree"
        git(repo, "clone", str(repo), str(worktree))
        repo = worktree
    monkeypatch.setattr(_jobs, "ticket_ttl", lambda: timedelta(seconds=30))
    script = fakes.install(monkeypatch)
    script.request_approval = True
    script.approval_overrides = {"arguments": {"command": "git rm -- old.txt"}}

    thread, box = _run_in_thread(
        engine_name=engine, cwd=str(repo), root=str(repo.parent), task="run a risky tool",
        db_path=db, registry_db=registry_db, timeout=30,
    )
    try:
        queue = ApprovalQueue(_registry.registry_store(registry_db))
        ticket = _wait_for_one_ticket(queue, thread=thread, box=box)
        registry = _registry.Registry(_store.build_store(db), registry_db)
        assert registry.decide(ticket, "rejected", "owner", "use a safer command")
        thread.join(timeout=10)
    finally:
        assert not thread.is_alive()

    assert ticket.request.payload["ticket_class"] == "delete_files"
    result = box["result"]
    assert result.status == "failed"
    assert "Rejected by owner: use a safer command" in result.error


@pytest.mark.parametrize("strict", [False, True])
def test_writer_edit_in_checkout_needs_no_ticket(writer, monkeypatch, strict):
    repo, db, registry_db, _ = writer

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        edit = ApprovalRequest(
            provider="claude-code", kind="tool", name="Write",
            arguments={"file_path": str(repo / "new.txt"), "content": "example"}, cwd=str(repo),
        )
        assert (await gate(edit)).action == "allow"
        assert "edit" in gate.channel.hand.policies[repo].tool_classes
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn, strict=strict)
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    assert meta["registry_ticket_ids"] == []
    assert len(registry.card_audit(meta)) == 1


def test_supervised_writer_edit_in_checkout_needs_no_ticket(writer, monkeypatch):
    repo, db, registry_db, flags = writer
    assert cli.main(["approver-credential", "autonomy", "--mode", "supervised", "--preset", "solo-dev", *flags]) == 0
    decisions = []

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        edit = ApprovalRequest(
            provider="claude-code", kind="tool", name="Write",
            arguments={"file_path": str(repo / "new.txt"), "content": "example"}, cwd=str(repo),
        )
        decisions.append((await gate(edit)).action)
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn)
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    assert meta["registry_ticket_ids"] == []
    assert decisions == ["allow"]


def test_owner_revokes_supervised_edit_card(writer, monkeypatch):
    repo, db, registry_db, flags = writer
    assert cli.main(["approver-credential", "autonomy", "--mode", "supervised", "--preset", "solo-dev", *flags]) == 0

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        edit = ApprovalRequest(provider="claude-code", kind="tool", name="Write",
                               arguments={"file_path": str(repo / "new.txt")}, cwd=str(repo))
        assert (await gate(edit)).action == "allow"
        assert (await gate(request(repo, "bridge-edit Write"))).action == "deny"
        card = next(card for card in gate.channel.hand.selection.cards if card.action_class == "edit_in_checkout")
        assert gate.channel.registry.queue.revoke_card(card.card_id, credential=_credentials.load(registry_db))
        assert (await gate(edit)).action == "deny"
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn)
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    assert len(meta["registry_ticket_ids"]) == 2
    assert len(registry.card_audit(meta)) == 1


def test_writer_edit_targets_are_confined(writer, monkeypatch):
    repo, db, registry_db, flags = writer
    assert cli.main(["approver-credential", "autonomy", "--mode", "supervised", "--preset", "solo-dev", *flags]) == 0
    outside = repo.parent / "outside"
    outside.mkdir()
    inside = repo / "inside"
    inside.mkdir()
    link = repo / "outside-link"
    inside_link = repo / "inside-link"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(inside_link), str(inside)], check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
        inside_link.symlink_to(inside, target_is_directory=True)

    async def turn(engine, prompt, name, **_options):
        try:
            gate = engine.kwargs["config"].approval_gate
            temp = Path(gate.temp_dir)
            allowed = [repo / "new.txt", temp / "new.txt", inside / ".." / "new.txt", inside_link / "new.txt"]
            held = [outside / "new.txt", repo / ".." / "outside" / "new.txt",
                    link / "new.txt", link / ".." / repo.name / "new.txt", repo / ".git" / "hooks" / "pre-commit"]
            for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                key = "notebook_path" if tool == "NotebookEdit" else "file_path"
                for path in allowed + held:
                    edit = ApprovalRequest(provider="claude-code", kind="tool", name=tool,
                                           arguments={key: str(path)}, cwd=str(repo))
                    assert (await gate(edit)).action == ("allow" if path in allowed else "deny"), (tool, path)
        finally:
            # POSIX Git sees these directory symlinks as untracked files.
            for path in (link, inside_link):
                path.rmdir() if os.name == "nt" else path.unlink()
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn)
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    assert not git(repo, "status", "--porcelain").strip()
    assert len(meta["registry_ticket_ids"]) == 20
    assert all(registry.inspect(ticket).request.payload["ticket_class"] == "unknown"
               for ticket in meta["registry_ticket_ids"])
    assert len(registry.card_audit(meta)) == 16


def test_review_edits_require_tickets(writer, monkeypatch):
    repo, db, registry_db, _ = writer

    async def turn(engine, prompt, name, **kwargs):
        gate = engine.kwargs["config"].approval_gate
        for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            key = "notebook_path" if tool == "NotebookEdit" else "file_path"
            edit = ApprovalRequest(provider="claude-code", kind="tool", name=tool,
                                   arguments={key: str(repo / "new.txt")}, cwd=str(repo))
            assert (await gate(edit)).action == "deny"
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn, profile="review")
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    assert len(meta["registry_ticket_ids"]) == 4


def test_standard_system_lfs_filters_allow_local_git_on_posix(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    system_config = tmp_path / "gitconfig"
    filters = (
        '[filter "lfs"]\n'
        "clean = git-lfs clean -- %f\n"
        "smudge = git-lfs smudge -- %f\n"
        "process = git-lfs filter-process\n"
        "required = true\n"
    )
    system_config.write_text(filters, encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system_config))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    git(repo, "init")
    # Exercise the POSIX policy with real Git config output on either platform.
    monkeypatch.setattr(_coder_actions, "os", SimpleNamespace(name="posix", path=os.path))

    assert _coder_actions._git_execution_is_local(repo, repo / ".git", writes=True)
    git(repo, "config", "--local", "filter.lfs.process", "git-lfs filter-process")
    assert not _coder_actions._git_execution_is_local(repo, repo / ".git", writes=False)
    git(repo, "config", "--local", "--unset", "filter.lfs.process")
    system_config.write_text(filters.replace("git-lfs filter-process", "custom-filter"), encoding="utf-8")
    assert not _coder_actions._git_execution_is_local(repo, repo / ".git", writes=True)


def test_writer_commits_and_cleans_up_with_audited_cards(writer, monkeypatch, capsys):
    repo, _, registry_db, flags = writer
    # Codex writers require a full clone with its own Git metadata.
    worktree = repo.parent / "task-worktree"
    git(repo, "clone", str(repo), str(worktree))
    git(worktree, "config", "user.name", "Bridge Trial")
    git(worktree, "config", "user.email", "bridge@example.invalid")
    writer = (worktree, *writer[1:])
    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        temp = Path(gate.temp_dir)
        (temp / "probe.txt").write_text("temp", encoding="utf-8")
        (worktree / "test_probe.py").write_text("def test_probe():\n    assert True\n", encoding="utf-8")
        (worktree / "scratch").mkdir()
        (worktree / "scratch" / "probe.txt").write_text("scratch", encoding="utf-8")
        python = Path(sys.executable).as_posix()
        venv = (temp / "venv").as_posix()
        cases = [
            ("git rev-parse --git-common-dir", ["git", "rev-parse", "--git-common-dir"]),
            ("git status --short", ["git", "status", "--short"]),
            ('git add -- test_probe.py', ["git", "add", "--", "test_probe.py"]),
            ('git commit -m "Add trial test"', ["git", "commit", "-m", "Add trial test"]),
            (f'"{python}" -m pytest -q -p no:cacheprovider test_probe.py',
             [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_probe.py"]),
            (f'"{python}" -m venv --copies --without-pip "{venv}"',
             [python, "-m", "venv", "--copies", "--without-pip", venv]),
        ]
        for command, argv in cases:
            assert (await gate(request(worktree, command, provider="codex"))).action == "allow", command
            subprocess.run(
                argv,
                cwd=worktree,
                check=True,
                capture_output=True,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
        assert (temp / "venv" / "pyvenv.cfg").is_file()
        for target in (worktree / "scratch", temp / "probe.txt"):
            shell = (
                f'Remove-Item -LiteralPath "{target.as_posix()}" -Recurse -Force'
                if os.name == "nt" else f'rm -rf -- "{target.as_posix()}"'
            )
            assert (await gate(request(worktree, shell, provider="codex"))).action == "allow", shell
            argv = (
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", shell]
                if os.name == "nt" else ["rm", "-rf", "--", str(target)]
            )
            subprocess.run(argv, cwd=worktree, check=True, capture_output=True)
            assert not target.exists()
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn, engine="codex")
    assert result.status == "done", result.error
    assert git(worktree, "log", "-1", "--format=%s").strip() == "Add trial test"
    assert not (worktree / "scratch").exists()
    with _registry.registry_store(registry_db) as store:
        assert store.items(prefix=DEFAULT_PREFIX) == []
    capsys.readouterr()
    assert cli.main(["status", result.job_id, "--json", *flags]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["registry_ticket_ids"] == []
    assert status["coder_cards_revoked"]
    assert not Path(status["temp_dir"]).exists()
    assert len(status["card_approvals"]) == 8
    assert all(len(receipt["chain"]) == 2 and receipt["task_id"] == result.job_id for receipt in status["card_approvals"])
    assert status["card_approvals"][3]["command"] == 'git commit -m "Add trial test"'
    assert cli.main(["result", result.job_id, *flags]) == 0
    assert 'approved git commit -m "Add trial test"' in capsys.readouterr().out


@pytest.mark.parametrize("status", ["done", "failed"])
def test_job_end_revokes_unused_copies(writer, monkeypatch, status):
    repo, _, _, _ = writer
    seen = {}

    async def turn(engine, prompt, name, **_options):
        seen["channel"] = engine.kwargs["config"].approval_gate.channel
        assert seen["channel"].hand is not None
        if status == "failed":
            raise RuntimeError("Writer turn failed")
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn)
    assert result.status == status, result.error
    if status == "failed":
        assert "Writer turn failed" in result.error
    # Bypass the closed channel to exercise the queue's durable revocation.
    decision = seen["channel"]._submit(request(repo, "git status"), "replay")
    assert isinstance(decision, tuple) and isinstance(decision[0], ApprovalTicket)


def test_cancel_revokes_writer_copies(writer, monkeypatch):
    repo, db, registry_db, flags = writer
    store = _store.build_store(db)
    jobs = _store.build_job_registry(store)
    registry = _registry.Registry(store, registry_db)
    job_id, pid = "cancel-writer", 12345
    jobs.write(job_id, "Exercise writer cancellation", tool_name="codex", status="running")
    _store.write_meta(store, job_id, {"cwd": str(repo), "pid": pid, "registry_db": str(registry_db)})
    hand = registry.copy_coder_hand(
        job_id, job_id, repo, None, datetime.now(UTC) + timedelta(minutes=5), network="off",
    )
    assert hand is not None
    channel = _registry.ApprovalChannel(
        registry, job_id, "revision", "digest", timedelta(minutes=1), 0.01,
        lambda: None, lambda: None, lambda: None, hand=hand,
    )
    status_request = request(repo, "git status")
    assert isinstance(channel._submit(status_request, "before cancel"), CardApproval)

    alive = {pid}
    monkeypatch.setattr(_lockfile, "_pid_alive", alive.__contains__)
    monkeypatch.setattr(cli, "_process_matches_bridge", lambda _: True)
    monkeypatch.setattr(cli, "_kill_process_tree", lambda worker_pid, **kwargs: alive.remove(worker_pid))
    assert cli.main(["cancel", job_id, "--reason", "Cancel the test writer", *flags]) == 0
    job = _jobs.find_job(store, jobs, job_id)
    assert job["status"] == "interrupted"
    assert job["coder_cards_revoked"]

    # The stopped worker never reached its own finalizer. The registry still refuses its copy.
    decision = channel._submit(status_request, "after cancel")
    assert isinstance(decision, tuple) and isinstance(decision[0], ApprovalTicket)


@pytest.mark.parametrize("network", ["on", "off"])
def test_github_reads_spend_cards_only_with_network_access(writer, tmp_path, monkeypatch, network):
    repo, db, registry_db, _ = writer
    # Cards approve gh only when the repository gh resolves is the checkout's origin.
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.delenv("GH_HOST", raising=False)
    fakes.install_fake_gh(tmp_path / "bin", monkeypatch)
    git(repo, "remote", "add", "origin", "https://github.com/example/repo.git")
    reads = [
        "gh pr view 42 --json title",
        "gh pr list --head topic",
        "gh run list --limit 3",
        "gh run view 10 --log",
        "gh api repos/example/repo/pulls/42/comments --paginate",
    ]
    held = [
        "gh pr edit 42 --body changed", "gh run rerun 10",
        "gh api repos/example/repo/pulls/42/comments -X POST",
        "gh api repos/example/repo/pulls/42/comments --method=DELETE",
        "gh api repos/example/repo/pulls/42/comments -f body=changed",
        "gh api repos/example/repo/pulls/42/comments -F body=changed",
        "gh api repos/example/repo/pulls/42/comments --input change.json",
        "gh pr view 42 --web",
    ]
    allowed = reads if network == "on" else []
    if network == "off":
        held.extend(reads)

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        for command in allowed:
            assert (await gate(request(repo, command, provider="codex"))).action == "allow", command
        for command in held:
            assert (await gate(request(repo, command, provider="codex"))).action == "deny", command
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn, engine="codex", network=network)
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    assert len(meta["registry_ticket_ids"]) == len(held)
    assert [receipt["command"] for receipt in registry.card_audit(meta)] == allowed


def test_external_and_unconfined_requests_file_one_use_tickets(writer, monkeypatch):
    repo, db, registry_db, _ = writer
    outside = repo.parent / "other"
    outside.mkdir()
    git(outside, "init")
    junction = repo / "link"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)], check=True, capture_output=True)
    else:
        junction.symlink_to(outside, target_is_directory=True)
    for name in ("creds.pem", "id_deploy/note.txt", "release.JKS", "service-credentials.json"):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")
    commands = [
        "git push origin feat/writer", "git push origin feat/writer", "git fetch origin",
        "gh pr edit 1 --body changed", "gh issue comment 1 --body changed",
        "python -m pip install requests", "npm install",
        f'git -C "{outside.as_posix()}" status', "git --git-dir=../other/.git status",
        "git add -- ../other.txt", "git add -- link/outside.txt",
        "git add -- creds.pem", "git add -- old.txt id_deploy/note.txt",
        "git add -- release.JKS", "git add -- service-credentials.json",
        "git commit -F ../other/message.txt", "rm -rf old.txt", "rm -rf link",
        "rm -rf ../other", "mkdir ../outside", "git status && git push origin feat/writer",
        "python -m pytest --basetemp ../other", "python -m pytest --basetemp=../other",
        "python -m mypy --cache-dir=../other", "python -m venv ../other-env",
        "python -m pytest C:/ProgramData/live/tests", "git status > ../other.txt",
    ]

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        for command in commands:
            assert (await gate(request(repo, command))).action == "deny", command
        git(repo, "config", "core.hooksPath", "../other")
        assert (await gate(request(repo, "git commit -m 'Should ask'"))).action == "deny"
        extra = request(repo, "git status", provider="codex", additionalPermissions={"network": True})
        assert (await gate(extra)).action == "deny"
        edit = ApprovalRequest(
            provider="claude-code", kind="tool", name="Write",
            arguments={"file_path": str(outside / "escape.txt"), "content": "outside"}, cwd=str(repo),
        )
        assert (await gate(edit)).action == "deny"
        junction.unlink()
        for name in ("creds.pem", "id_deploy/note.txt", "release.JKS", "service-credentials.json"):
            (repo / name).unlink()
        (repo / "id_deploy").rmdir()
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn)
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    assert len(meta["registry_ticket_ids"]) == len(commands) + 3
    assert all(registry.inspect(ticket).operator_only for ticket in meta["registry_ticket_ids"])
    # The status segment is checked before the push requires a ticket.
    assert [entry["command"] for entry in registry.card_audit(meta)] == ["git status"]


def test_original_revocation_and_registry_isolation(writer, monkeypatch):
    repo, db, registry_db, _ = writer

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        assert (await gate(request(repo, "git status"))).action == "allow"
        registry = gate.channel.registry
        (receipt,) = registry.queue.list_card_approvals()
        assert registry.queue.revoke_card(receipt.chain[0], credential=_credentials.load(registry_db))
        assert (await gate(request(repo, "git status"))).action == "deny"
        return Envelope(payload="done")

    assert run(writer, monkeypatch, turn).status == "done"

    async def unprovisioned(engine, prompt, name):
        gate = engine.kwargs["config"].approval_gate
        assert gate.channel.hand is None
        assert (await gate(request(repo, "git status"))).action == "deny"
        return Envelope(payload="done")

    sibling = db.with_suffix(".registry.sqlite")
    isolated = (repo, db, None, [])
    result = run(isolated, monkeypatch, unprovisioned)
    assert result.status == "done", result.error
    with _registry.registry_store(sibling) as store:
        assert len(store.items(prefix=DEFAULT_PREFIX)) == 1
    assert len(_registry.Registry(_store.build_store(db), registry_db).queue.list_card_approvals()) == 1


def test_edit_through_in_checkout_link_to_production_is_a_production_task(writer):
    """Codex P1 on #470: classify the resolved target, not the literal path."""
    repo, _db, _registry_db, _flags = writer
    production = repo / "production"
    production.mkdir()
    alias = repo / "alias"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(production)], check=True, capture_output=True)
    else:
        alias.symlink_to(production, target_is_directory=True)
    workspace = _coder_actions.Workspace.capture(repo, None, autonomy=True)

    def write(path: Path) -> ApprovalRequest:
        return ApprovalRequest(provider="claude-code", kind="tool", name="Write",
                               arguments={"file_path": str(path), "content": "x"}, cwd=str(repo))

    assert workspace.classify(write(production / "settings.yml")) == "production_task"
    assert workspace.classify(write(alias / "settings.yml")) == "production_task"
    assert workspace.classify(write(repo / "notes.txt")) == "edit_in_checkout"


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("command", [
    "mkdir -p out && (pytest tests/x.py > out/log &) ; sleep 100; tail out/log",
    "git status && arbitrary-command",
])
def test_unknown_compound_writer_request(writer, monkeypatch, strict, command):
    repo, db, registry_db, _ = writer

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        decision = await gate(request(repo, command))
        assert decision.action == "deny"
        expected = (
            "Approval ticket expired without a decision; do not retry the same command"
            if strict else _approvals.AUTO_WRITER_DENIAL
        )
        assert decision.message == expected
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn, strict=strict)
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    tickets = [registry.inspect(ticket) for ticket in meta["registry_ticket_ids"]]
    if strict:
        assert len(tickets) == 1
        assert tickets[0].request.payload["ticket_class"] == "unknown"
        assert tickets[0].request.payload["arguments"]["command"] == command
    else:
        assert tickets == []
        assert registry.card_audit(meta) == []
        with _registry.registry_store(registry_db) as store:
            assert store.items(prefix=DEFAULT_PREFIX) == []


@pytest.mark.parametrize("command, card_commands", [
    ("python -m venv v1", ["python -m venv v1"]),
    ("python -B -m pytest -q", ["python -B -m pytest -q"]),
    ("git -C . status", ["git -C . status"]),
    ("git status && python -m venv v2", ["git status", "python -m venv v2"]),
])
def test_auto_writer_accepts_legacy_cards_for_unknown_requests(writer, monkeypatch, command, card_commands):
    repo, db, registry_db, _ = writer

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        hand = gate.channel.hand
        assert hand is not None and hand.selection is None
        assert hand.workspace.classify(request(repo, card_commands[-1])) == "unknown"
        assert (await gate(request(repo, command))).action == "allow"
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn, strict=False)
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    assert meta["registry_ticket_ids"] == []
    assert sorted(receipt["command"] for receipt in registry.card_audit(meta)) == sorted(card_commands)


def test_auto_writer_denies_unknown_request_with_revoked_card(writer, monkeypatch):
    repo, _, registry_db, _ = writer
    unknown = request(repo, "python -m venv v1")

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        assert (await gate(unknown)).action == "allow"
        queue = gate.channel.registry.queue
        (receipt,) = queue.list_card_approvals()
        assert queue.revoke_card(receipt.chain[0], credential=_credentials.load(registry_db))
        decision = await gate(unknown)
        assert decision.action == "deny"
        assert decision.message == _approvals.AUTO_WRITER_DENIAL
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn, strict=False)
    assert result.status == "done", result.error
    with _registry.registry_store(registry_db) as store:
        assert store.items(prefix=DEFAULT_PREFIX) == []


def test_compound_cards_and_tickets(writer, monkeypatch):
    repo, db, registry_db, flags = writer
    assert cli.main(["approver-credential", "autonomy", "--mode", "supervised", "--preset", "solo-dev", *flags]) == 0
    (repo / "child").mkdir()
    checkout = repo.as_posix()
    bash_checkout = f"/{checkout[0].lower()}{checkout[2:]}" if os.name == "nt" else checkout
    approved = [
        (f'cd "{checkout}" && git status --short', "claude-code"),
        ("cd child && pwd", "claude-code"),
        (f'cd "{checkout}" 2>/dev/null || cd {bash_checkout}; pwd; git status --short; '
         'git log --oneline -5; ls -la', "claude-code"),
        ("powershell -Command 'git add -- a.py b.py; git commit -m \"x\"'", "codex"),
    ]
    held = [
        ("cd C:/Users; ls", "claude-code"),
        ("git status; git push origin main", "claude-code"),
        ("echo $(whoami)", "claude-code"),
        ("git status & git push", "claude-code"),
        ("cd child; pwd", "claude-code"),
        ("pwd | cd child && pwd", "claude-code"),
        ("powershell -Command 'git add a; git push origin main'", "codex"),
    ]

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        for command, provider in approved + held:
            expected = "allow" if (command, provider) in approved else "deny"
            assert (await gate(request(repo, command, provider=provider))).action == expected, command
        return Envelope(payload="done")

    result = run(writer, monkeypatch, turn)
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    tickets = [registry.inspect(ticket).request for ticket in meta["registry_ticket_ids"]]
    assert len(tickets) == len(held)
    assert [ticket.payload["arguments"]["command"] for ticket in tickets] == [c for c, _ in held]
    assert tickets[1].payload["ticket_class"] == "push_default_branch"
    assert tickets[-1].payload["ticket_class"] == "push_default_branch"


@pytest.mark.parametrize("command, segment_classes", [
    ("git rm -- old.txt", None),
    ("git status && git rm -- old.txt", ["checks_in_checkout", "delete_files"]),
])
def test_auto_writer_without_hand_files_classified_ticket_on_fresh_registry(
    writer, monkeypatch, command, segment_classes,
):
    repo, db, _, _ = writer
    registry_db = repo.parent / "fresh" / "registry.sqlite"

    async def turn(engine, prompt, name, **_options):
        gate = engine.kwargs["config"].approval_gate
        assert gate.channel.hand is None
        assert not registry_db.exists()
        decision = await gate(request(repo, command))
        assert decision.action == "deny"
        assert decision.message == "Approval ticket expired without a decision; do not retry the same command"
        return Envelope(payload="done")

    result = run((repo, db, registry_db, []), monkeypatch, turn, strict=False)
    assert result.status == "done", result.error
    registry = _registry.Registry(_store.build_store(db), registry_db)
    meta = _store.read_meta(registry.job_store, result.job_id)
    (ticket_id,) = meta["registry_ticket_ids"]
    ticket = registry.inspect(ticket_id)
    assert ticket is not None and ticket.request is not None and ticket.operator_only
    assert ticket.request.payload["ticket_class"] == "delete_files"
    assert ticket.request.payload["arguments"]["command"] == command
    assert ticket.request.payload.get("segment_ticket_classes") == segment_classes
    with _registry.registry_store(registry_db) as store:
        assert len(store.items(prefix=DEFAULT_PREFIX)) == 1
