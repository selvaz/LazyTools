"""Tests for safely updating a pull-request branch from the default branch."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from lazytools.code_bridge import _gh, _pr_update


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
