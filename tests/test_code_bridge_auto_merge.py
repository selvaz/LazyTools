"""Tests for owner-authorized dispatcher auto-merge."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from lazybridge.policy import ApprovalCard, CardMatcher

from lazytools.code_bridge import _auto_merge

HEAD = "b" * 40


def card(**changes: Any) -> _auto_merge.MergeCard:
    values = {"card": ApprovalCard(card_id="card-1", action_class="merge", tier="sensitive",
                                   matcher=CardMatcher(command=("gh", "pr", "merge"), network="on")),
              "repo": "owner/repo"}
    values.update(changes)
    return _auto_merge.MergeCard(**values)


def pr_data(*, review_head: str = HEAD, checks: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {"headRefOid": HEAD, "baseRefName": "main", "files": [{"path": "src/a.py"}],
            "additions": 4, "deletions": 2,
            "comments": [{"body": "<!-- independent-review v1 -->\nverdict: no-blocking\nhead: " + review_head}],
            "statusCheckRollup": [{"conclusion": "SUCCESS"}] if checks is None else checks}


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list[tuple[str, ...]], dict[str, Any]]:
    registry = tmp_path / "registry.db"
    registry.touch()
    calls: list[tuple[str, ...]] = []
    current = pr_data()

    def gh(_cwd: Path, *args: str) -> str:
        calls.append(args)
        if args[:2] == ("repo", "view"):
            return json.dumps({"nameWithOwner": "owner/repo", "defaultBranchRef": {"name": "main"}})
        if args[:2] == ("pr", "view"):
            return json.dumps(current)
        return ""

    monkeypatch.setattr(_auto_merge, "_gh", gh)
    monkeypatch.setattr(_auto_merge, "_live_cards", lambda _path: [card()])
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, "", ""))
    return registry, calls, current


def test_merges_reviewed_current_green_head(fake: tuple[Path, list[tuple[str, ...]], dict[str, Any]]) -> None:
    registry, calls, _ = fake
    assert _auto_merge.attempt(Path.cwd(), 42, registry) == (True, "card-1", HEAD)
    assert ("pr", "merge", "42", "--merge", "--match-head-commit", HEAD) in calls


def test_holds_when_head_moved_after_review(fake: tuple[Path, list[tuple[str, ...]], dict[str, Any]]) -> None:
    registry, calls, current = fake
    current["comments"][0]["body"] = current["comments"][0]["body"].replace(HEAD, "a" * 40)
    merged, reason, _ = _auto_merge.attempt(Path.cwd(), 42, registry)
    assert not merged and "current head" in reason and not any(call[:2] == ("pr", "merge") for call in calls)


@pytest.mark.parametrize("checks", [[], [{"status": "IN_PROGRESS"}], [{"conclusion": "FAILURE"}]])
def test_holds_when_checks_are_not_green(
    fake: tuple[Path, list[tuple[str, ...]], dict[str, Any]], checks: list[dict[str, str]],
) -> None:
    registry, _, current = fake
    current["statusCheckRollup"] = checks
    merged, reason, _ = _auto_merge.attempt(Path.cwd(), 42, registry)
    assert not merged and ("no checks" in reason or "not green" in reason)


def test_holds_when_card_expired_or_revoked(
    fake: tuple[Path, list[tuple[str, ...]], dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, _, _ = fake
    monkeypatch.setattr(_auto_merge, "_live_cards", lambda _path: [])
    assert _auto_merge.attempt(Path.cwd(), 42, registry)[1] == "no live merge card matches repo and base"


def test_holds_when_card_limits_refuse_path(
    fake: tuple[Path, list[tuple[str, ...]], dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, _, _ = fake
    monkeypatch.setattr(_auto_merge, "_live_cards", lambda _path: [card(forbidden_paths=("src/**",))])
    assert _auto_merge.attempt(Path.cwd(), 42, registry)[1] == "merge card change limits do not match"


def test_holds_when_repository_gate_refuses(
    fake: tuple[Path, list[tuple[str, ...]], dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, _, _ = fake
    responses = iter([subprocess.CompletedProcess([], 0, "safe_merge", ""),
                      subprocess.CompletedProcess([], 1, "", "")])
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: next(responses))
    assert _auto_merge.attempt(Path.cwd(), 42, registry)[1] == "repository merge gate refused"
