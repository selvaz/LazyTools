"""Dispatcher reviewer continuity through the bridge worker and Codex protocol."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from lazybridge.engines.codex.app_server import CodexAppServerClient

from lazytools.code_bridge import _dispatch_launch, _jobs, _launch, _reviewer_memory, _store, cli
from lazytools.projects.task_service import TaskPrincipal

PR_URL = "https://github.com/owner/repo/pull/"
PR_KEY = "code-bridge:pr-review:owner/repo#"

# Keep conversation history on disk across distinct app-server invocations.
APP_SERVER = """
import json
import sys
import uuid
from pathlib import Path

state = Path(sys.argv[1])

def send(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

for line in sys.stdin:
    message = json.loads(line)
    method = message["method"]
    params = message.get("params", {})
    if method == "initialized":
        continue
    request_id = message["id"]
    if method == "initialize":
        send(id=request_id, result={})
    elif method in ("thread/start", "thread/resume"):
        thread_id = params.get("threadId") or uuid.uuid4().hex
        thread_path = state / thread_id
        if method == "thread/resume" and not thread_path.exists():
            send(id=request_id, error={"code": -32603, "message": "failed to read rollout for " + thread_id})
            continue
        history = thread_path.read_text() if method == "thread/resume" else ""
        send(id=request_id, result={"thread": {"id": thread_id}})
    elif method == "turn/start":
        assert params["threadId"] == thread_id
        task = params["input"][0]["text"].splitlines()[-1]
        thread_path.write_text(history + task + "\\n")
        text = f"Earlier turns: {history or 'none'}\\nverdict: no-blocking"
        if task == "invalid verdict":
            text = "Review output without a verdict"
        turn = {"id": uuid.uuid4().hex, "status": "inProgress"}
        send(id=request_id, result={"turn": turn})
        turn.update(status="completed", items=[{"type": "agentMessage", "text": text}])
        send(method="turn/completed", params={"threadId": thread_id, "turn": turn})
    else:
        raise AssertionError(method)
"""


@pytest.fixture
def native_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cwd = tmp_path / "checkout"
    cwd.mkdir()
    subprocess.run(["git", "init", "-q", str(cwd)], check=True)
    subprocess.run(["git", "-C", str(cwd), "remote", "add", "origin", "https://github.com/Owner/Repo.git"], check=True)
    monkeypatch.setenv("LAZYBRIDGE_SESSIONS_FILE", str(tmp_path / "aliases.json"))
    script = tmp_path / "codex.py"
    script.write_text(APP_SERVER, encoding="utf-8")
    rollouts = tmp_path / "rollouts"
    rollouts.mkdir()
    monkeypatch.setattr(
        CodexAppServerClient, "_spawn_command", lambda *_args: (sys.executable, str(script), str(rollouts)),
    )
    db_path = tmp_path / "jobs.sqlite"
    with _store.build_store(db_path) as store:
        for writer in ("writer-1", "writer-2"):
            _store.build_job_registry(store).write(writer, "write", tool_name="claude", status="done")
            _store.write_meta(store, writer, {"native_id": writer + "-session"})

    def review(task: str, *, pr: int = 7, writer: str = "writer-1", remember: bool = True,
               network: str | None = None) -> tuple[str, str]:
        authorization = None
        if remember:
            with _store.build_store(db_path) as store:
                authorization = _reviewer_memory.authorize(
                    store, PR_KEY + str(pr), writer, _jobs._git_head(cwd),
                )
        result = _jobs.run_job(
            engine_name="codex", cwd=str(cwd), task=task, db_path=db_path, root=str(cwd),
            profile="review", intentional_review=True, review_of=writer, network=network,
            review_pr=PR_URL + str(pr) if remember else None, timeout=10,
            review_authorization=authorization,
        )
        assert result.status == "done", result.error
        with _store.build_store(db_path) as store:
            row = _store.read_meta(store, result.job_id)
            assert row and row["native_id"]
            return row["native_id"], result.text

    return review, rollouts, db_path


def test_native_review_remembers_previous_round_after_writer_changes(native_review: Any) -> None:
    review, _, db_path = native_review
    first_id, first_text = review("first head")
    assert "Earlier turns: none" in first_text

    opt_out_id, opt_out_text = review("opted-out head", remember=False)
    assert opt_out_id != first_id
    assert "Earlier turns: none" in opt_out_text

    second_id, second_text = review("second head", writer="writer-2")
    assert second_id == first_id
    assert "Earlier turns: first head" in second_text

    other_id, other_text = review("other PR", pr=8)
    assert other_id not in {first_id, opt_out_id}
    assert "Earlier turns: none" in other_text
    with _store.build_store(db_path) as store:
        assert store.read(PR_KEY + "7") == first_id
        assert store.read(PR_KEY + "8") == other_id


def test_unreadable_codex_rollout_starts_fresh_and_replaces_memory(native_review: Any) -> None:
    review, rollouts, _ = native_review
    lost_id, _ = review("lost head")
    (rollouts / lost_id).unlink()

    new_id, new_text = review("replacement head")
    assert new_id != lost_id
    assert "Earlier turns: none" in new_text
    resumed_id, resumed_text = review("third head")
    assert resumed_id == new_id
    assert "Earlier turns: replacement head" in resumed_text


@pytest.mark.parametrize("foreign", ["another-pr", "writer", "unbound", "generic-read"])
def test_worker_rejects_foreign_native_history(native_review: Any, foreign: str) -> None:
    review, rollouts, db_path = native_review
    other_id, _ = review("foreign history", pr=8)
    candidate = {
        "another-pr": other_id, "writer": "writer-1-session", "unbound": "unknown", "generic-read": "generic-read",
    }[foreign]
    (rollouts / candidate).write_text("foreign history", encoding="utf-8")
    with _store.build_store(db_path) as store:
        store.write(PR_KEY + "7", candidate)
        if foreign in ("writer", "generic-read"):
            key = "code-bridge:native-policy:codex:"
            binding = store.read(key + other_id)
            binding["review_pr"] = PR_KEY + "7"
            if foreign == "generic-read":
                binding.pop("review_pr")
                binding.pop("reviewer_role")
            _launch.bind_native(store, "codex", candidate, binding)

    native_id, result = review("current PR")
    assert native_id != candidate
    assert "Earlier turns: none" in result


def test_invalid_verdict_does_not_seed_a_later_round(native_review: Any) -> None:
    review, _, db_path = native_review
    first_id, _ = review("first head")
    invalid_id, _ = review("invalid verdict")
    assert invalid_id == first_id
    with _store.build_store(db_path) as store:
        assert store.read(PR_KEY + "7") is None
    new_id, result = review("fresh head")
    assert new_id != first_id
    assert "Earlier turns: none" in result


def test_ordinary_run_cannot_seed_dispatcher_reviewer_memory(native_review: Any) -> None:
    review, _, db_path = native_review
    remembered_id, _ = review("authorized head")

    with pytest.raises(ValueError, match="valid authorization"):
        _jobs.run_job(
            engine_name="codex", cwd=str(db_path.parent / "checkout"), task="unrelated prompt",
            db_path=db_path, root=str(db_path.parent / "checkout"), profile="review",
            intentional_review=True, review_of="writer-1", review_pr=PR_URL + "7", timeout=10,
        )

    with _store.build_store(db_path) as store:
        assert store.read(PR_KEY + "7") == remembered_id


def test_dispatcher_authorization_is_tied_to_reviewed_head(native_review: Any) -> None:
    _, _, db_path = native_review
    cwd = db_path.parent / "checkout"
    with _store.build_store(db_path) as store:
        authorization = _reviewer_memory.authorize(store, PR_KEY + "7", "writer-1", "different-head")

    with pytest.raises(ValueError, match="valid authorization"):
        _jobs.run_job(
            engine_name="codex", cwd=str(cwd), task="review current head", db_path=db_path, root=str(cwd),
            profile="review", intentional_review=True, review_of="writer-1", review_pr=PR_URL + "7",
            review_authorization=authorization, timeout=10,
        )


def test_policy_change_starts_fresh(native_review: Any) -> None:
    review, _, _ = native_review
    first_id, _ = review("network on")
    second_id, result = review("network off", network="off")
    assert second_id != first_id
    assert "Earlier turns: none" in result


@pytest.mark.parametrize(("writer", "memory", "expect_pr"), [
    ("claude", True, True),
    ("claude", False, False),
    ("codex", True, False),
])
def test_dispatcher_passes_identity_only_for_enabled_codex_review(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, writer: str, memory: bool, expect_pr: bool,
) -> None:
    principal = TaskPrincipal(actor="dispatcher", role="orchestrator", projects=("p",))
    db_path = tmp_path / "jobs.sqlite"
    launcher = _dispatch_launch.BridgeLauncher(str(db_path), principal, "p", reviewer_memory=memory)
    monkeypatch.setattr(launcher, "_git", lambda *_args: "")
    monkeypatch.setattr(_dispatch_launch._installed, "installed_engines", lambda: {"codex", "claude"})
    monkeypatch.setattr(_dispatch_launch._cloud, "repo_slug", lambda _cwd: "owner/repo")
    monkeypatch.setattr(_dispatch_launch._gh, "pr_comment", lambda *_args: None)

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert "--session" not in command
        assert ("--review-pr" in command) == expect_pr
        if expect_pr:
            assert command[command.index("--review-pr") + 1] == PR_URL + "7"
            token = _kwargs["env"]["LAZYTOOLS_REVIEW_AUTHORIZATION"]
            with _store.build_store(db_path) as store:
                evidence = store.read(_reviewer_memory.AUTH_PREFIX + token)
            assert evidence["writer_job"] == "writer-job"
            assert evidence["head"] == "head"
        return subprocess.CompletedProcess(
            command, 0, json.dumps({"event": "result", "status": "done", "result": "verdict: no-blocking"}), "",
        )

    monkeypatch.setattr(_dispatch_launch.subprocess, "run", run)
    assert launcher.independent_review(tmp_path, "writer-job", writer, "base", "head", PR_URL + "7")["status"] == "reviewed"


def test_reviewer_memory_opt_out_config_and_cli(tmp_path: Path) -> None:
    config = tmp_path / "code-bridge.toml"
    assert _reviewer_memory.enabled(config)
    config.write_text("[review]\nmemory = false\n", encoding="utf-8")
    assert not _reviewer_memory.enabled(config)
    parser = cli.build_parser()
    assert not parser.parse_args(["dispatch", "--project", "p"]).no_reviewer_memory
    assert parser.parse_args(["dispatch", "--project", "p", "--no-reviewer-memory"]).no_reviewer_memory


def test_wrong_repository_is_refused() -> None:
    assert _reviewer_memory.pr_number("OWNER/REPO", PR_URL + "7") == 7
    with pytest.raises(ValueError, match="does not identify"):
        _reviewer_memory.pr_number("owner/other", PR_URL + "7")
