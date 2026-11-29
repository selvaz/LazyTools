"""Tests for safely updating a pull-request branch from the default branch."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lazytools.code_bridge import _gh, _pr_update
from lazytools.code_bridge.cli import main

CREDENTIAL_ARGS = _pr_update._credential_args


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


def _write(repo: Path, text: str, message: str) -> str:
    (repo / "value.txt").write_text(text, encoding="utf-8")
    _git(repo, "add", "value.txt")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setattr(_pr_update, "_credential_args", lambda: ())
    bare, work = tmp_path / "remote.git", tmp_path / "work"
    _git(tmp_path, "init", "--bare", str(bare))
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.test")
    _write(work, "common\n", "initial")
    _git(work, "branch", "-M", "main")
    _git(work, "push", "-u", "origin", "main")
    _git(work, "checkout", "-b", "feature")
    (work / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(work, "add", "feature.txt")
    _git(work, "commit", "-m", "feature")
    _git(work, "push", "-u", "origin", "feature")

    def api(*args: str, **_kwargs: Any) -> dict[str, Any]:
        assert args == ("api", "repos/owner/repo/pulls/7")
        repository = {"default_branch": "main", "clone_url": str(bare), "full_name": "owner/repo"}
        return {"base": {"repo": repository}, "head": {"repo": repository, "ref": "feature"}}

    monkeypatch.setattr(_gh, "_json", api)
    return bare, work


def _tip(repo: Path, branch: str) -> str:
    return _git(repo, "rev-parse", f"refs/heads/{branch}")


def test_clean_update_pushes_merge_commit_only_to_head(remote: tuple[Path, Path]) -> None:
    bare, work = remote
    _git(work, "checkout", "main")
    default_before = _write(work, "main update\n", "main update")
    _git(work, "push", "origin", "main")

    result = _pr_update.update_pull_request("owner/repo", 7)

    head = _tip(bare, "feature")
    assert result["status"] == "updated"
    assert _git(bare, "rev-list", "--parents", "-n", "1", head).count(" ") == 2
    assert _git(bare, "merge-base", "--is-ancestor", default_before, head) == ""
    assert _tip(bare, "main") == default_before


def test_up_to_date_does_not_push(remote: tuple[Path, Path]) -> None:
    bare, _work = remote
    before = _tip(bare, "feature")

    result = _pr_update.update_pull_request("owner/repo", 7)

    assert result["status"] == "up-to-date"
    assert _tip(bare, "feature") == before


def test_refuses_when_head_is_the_default_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _pr_update,
        "_pull",
        lambda _repo, _pr: {
            "default": "main",
            "base_url": "https://github.com/owner/repo.git",
            "head": "main",
            "head_url": "https://github.com/owner/repo.git",
            "same_repo": True,
        },
    )

    with pytest.raises(RuntimeError, match="refusing to push the default branch main"):
        _pr_update.update_pull_request("owner/repo", 7)


def test_fork_pull_pushes_only_to_fork_head(
    remote: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, work = remote
    fork = tmp_path / "fork.git"
    _git(tmp_path, "clone", "--bare", str(base), str(fork))
    fork_before = _tip(fork, "feature")
    base_feature_before = _tip(base, "feature")
    _git(work, "checkout", "main")
    default = _write(work, "main update\n", "main update")
    _git(work, "push", "origin", "main")

    def api(*_args: str, **_kwargs: Any) -> dict[str, Any]:
        base_repo = {"default_branch": "main", "clone_url": str(base), "full_name": "owner/repo"}
        head_repo = {"clone_url": str(fork), "full_name": "contributor/repo"}
        return {"base": {"repo": base_repo}, "head": {"repo": head_repo, "ref": "feature"}}

    monkeypatch.setattr(_gh, "_json", api)

    assert _pr_update.update_pull_request("owner/repo", 7)["status"] == "updated"
    fork_after = _tip(fork, "feature")
    assert fork_after != fork_before
    assert _git(fork, "merge-base", "--is-ancestor", default, fork_after) == ""
    assert _tip(base, "feature") == base_feature_before


def test_network_calls_use_gh_credential_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def record(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 1 if args[0] == "merge-base" else 0, "", "")

    credentials = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")
    monkeypatch.setattr(_pr_update, "_pull", lambda *_args: {
        "default": "main", "base_url": "base", "head": "feature", "head_url": "head", "same_repo": False,
    })
    monkeypatch.setattr(_pr_update, "_credential_args", lambda: credentials)
    monkeypatch.setattr(_pr_update, "_git", record)

    assert _pr_update.update_pull_request("owner/repo", 7)["status"] == "updated"
    network = [args for args in calls if any(command in args for command in ("clone", "fetch", "push"))]
    assert [args[4] for args in network] == ["clone", "fetch", "fetch", "push"]
    assert all(args[:4] == credentials for args in network)


def test_credential_helper_uses_quoted_gh_bin(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = "C:\\Program Files\\GitHub CLI's\\gh.exe"
    monkeypatch.setenv("GH_BIN", gh)

    args = CREDENTIAL_ARGS()

    assert args[:3] == ("-c", "credential.helper=", "-c")
    assert args[3].startswith("credential.helper=!")
    assert shlex.split(args[3].removeprefix("credential.helper=!")) == [gh, "auth", "git-credential"]


def test_missing_gh_fails_closed(remote: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_pr_update, "_credential_args", CREDENTIAL_ARGS)
    monkeypatch.delenv("GH_BIN", raising=False)
    monkeypatch.setattr(_gh.shutil, "which", lambda _command: None)

    with pytest.raises(RuntimeError, match=r"GitHub CLI \(gh\) not found"):
        _pr_update.update_pull_request("owner/repo", 7)


def test_conflict_reports_paths_and_pushes_nothing(remote: tuple[Path, Path]) -> None:
    bare, work = remote
    _write(work, "feature version\n", "feature conflict")
    _git(work, "push", "origin", "feature")
    feature_before = _tip(bare, "feature")
    _git(work, "checkout", "main")
    default_before = _write(work, "main version\n", "main conflict")
    _git(work, "push", "origin", "main")

    result = _pr_update.update_pull_request("owner/repo", 7)

    assert result == {"repo": "owner/repo", "pr": 7, "status": "conflict", "conflicts": ["value.txt"]}
    assert _tip(bare, "feature") == feature_before
    assert _tip(bare, "main") == default_before


def test_cli_refuses_inside_a_task_context(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from lazytools.connectors.code_support import _policy

    called = False

    def update(*_args: object) -> dict[str, object]:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(_pr_update, "update_pull_request", update)
    token = _policy._task.set(object())  # type: ignore[arg-type]
    try:
        assert main(["pr-update", "owner/repo#7"]) == 1
    finally:
        _policy._task.reset(token)

    assert "not available inside a task-scoped context" in capsys.readouterr().err
    assert not called
