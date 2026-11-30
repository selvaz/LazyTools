"""Tests for owner-authorized dispatcher auto-merge."""

from __future__ import annotations

import json
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from lazybridge.ext.approval.cards import _CardState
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
    return {"headRefOid": HEAD, "baseRefName": "main", "changedFiles": 1,
            "additions": 4, "deletions": 2,
            "comments": [{"body": "<!-- independent-review v1 -->\nverdict: no-blocking\nhead: " + review_head,
                          "author": {"login": "reviewer"}, "authorAssociation": "OWNER",
                          "createdAt": "2026-01-01T00:00:00Z"}],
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
        if args[:2] == ("api", "user"):
            return "reviewer\n"
        if args[:3] == ("api", "--paginate", "--slurp"):
            return json.dumps([[{"filename": "src/a.py"}]])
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
    monkeypatch.setattr(_auto_merge, "_live_cards", lambda _path: [card(gate=("safe_merge",))])
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 1, "", ""))
    assert _auto_merge.attempt(Path.cwd(), 42, registry)[1] == "repository merge gate refused"


def test_gate_times_out_and_card_is_revalidated_before_merge(
    fake: tuple[Path, list[tuple[str, ...]], dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, calls, _ = fake
    selected = card(gate=("safe_merge",))
    live = [[selected], []]
    monkeypatch.setattr(_auto_merge, "_live_cards", lambda _path: live.pop(0))
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 0))
    assert _auto_merge.attempt(Path.cwd(), 42, registry)[1] == "selected merge card is no longer live"
    assert not any(call[:2] == ("pr", "merge") for call in calls)

    monkeypatch.setattr(_auto_merge, "_live_cards", lambda _path: [selected])
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: (_ for _ in ()).throw(
        subprocess.TimeoutExpired(args[0], kwargs["timeout"])))
    assert _auto_merge.attempt(Path.cwd(), 42, registry)[1] == "repository merge gate timed out"


def test_review_requires_authenticated_author_and_protocol_marker(fake: Any) -> None:
    registry, _, current = fake
    current["comments"][0]["author"]["login"] = "attacker"
    assert "independent review" in _auto_merge.attempt(Path.cwd(), 42, registry)[1]
    current["comments"][0]["author"]["login"] = "reviewer"
    current["comments"][0]["body"] = "quoted\n" + current["comments"][0]["body"]
    assert "independent review" in _auto_merge.attempt(Path.cwd(), 42, registry)[1]


def test_newest_review_for_head_wins(fake: Any) -> None:
    registry, _, current = fake
    blocking = dict(current["comments"][0], createdAt="2026-01-02T00:00:00Z",
                    body=f"<!-- independent-review v1 -->\nverdict: blocking\nhead: {HEAD}")
    current["comments"].append(blocking)
    assert "independent review" in _auto_merge.attempt(Path.cwd(), 42, registry)[1]


def test_dispatcher_review_result_is_preferred(fake: Any) -> None:
    registry, _, current = fake
    current["comments"] = []
    assert _auto_merge.attempt(Path.cwd(), 42, registry, reviewed_head=HEAD,
                               review_verdict="no-blocking")[0]


def test_file_count_and_rename_source_are_checked(fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    registry, _, current = fake
    current["changedFiles"] = 101
    assert "count mismatch" in _auto_merge.attempt(Path.cwd(), 42, registry)[1]
    current["changedFiles"] = 1
    monkeypatch.setattr(_auto_merge, "_changed_paths",
                        lambda *_args: ["safe/new.py", "protected/old.py"])
    monkeypatch.setattr(_auto_merge, "_live_cards",
                        lambda _path: [card(forbidden_paths=("protected/**",))])
    assert _auto_merge.attempt(Path.cwd(), 42, registry)[1] == "merge card change limits do not match"


def test_base_and_changed_line_limits(fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    registry, _, _ = fake
    monkeypatch.setattr(_auto_merge, "_live_cards", lambda _path: [card(base="release")])
    assert "repo and base" in _auto_merge.attempt(Path.cwd(), 42, registry)[1]
    monkeypatch.setattr(_auto_merge, "_live_cards", lambda _path: [card(max_changed_lines=5)])
    assert "change limits" in _auto_merge.attempt(Path.cwd(), 42, registry)[1]


def test_checkout_gate_is_never_read(fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    registry, _, _ = fake
    seen: list[Any] = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: seen.append(args) or
                        subprocess.CompletedProcess([], 0, "hostile", ""))
    assert _auto_merge.attempt(Path.cwd(), 42, registry)[0]
    assert not seen


def test_live_cards_reject_wrong_class_scope_tampering_expiry_and_revocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = card()
    digest = _auto_merge._scope_digest(record)
    signed = record.card.model_copy(update={"matcher": record.card.matcher.model_copy(
        update={"arguments": (digest,)})})

    class Store:
        def __init__(self, state: _CardState, value: _auto_merge.MergeCard) -> None:
            self.state, self.value = state, value

        def read(self, key: str) -> Any:
            if key == _auto_merge.MERGE_CARDS_KEY:
                return [{"card": self.value.card.model_dump(mode="json"),
                         "repo": self.value.repo, "base": self.value.base,
                         "max_changed_lines": self.value.max_changed_lines,
                         "forbidden_paths": list(self.value.forbidden_paths), "gate": []}]
            return self.state.model_dump(mode="json")

    active = _auto_merge.MergeCard(signed, "owner/repo")

    def install(value: _auto_merge.MergeCard, *, revoked: bool = False) -> None:
        store = Store(_CardState(cards={value.card.card_id: value.card},
                                 revoked={value.card.card_id} if revoked else set()), value)

        @contextmanager
        def tx(_path: Path):
            yield store
        monkeypatch.setattr(_auto_merge, "transaction", tx)

    install(active)
    assert _auto_merge._live_cards(Path("registry")) == [active]
    install(_auto_merge.MergeCard(signed, "attacker/repo"))
    assert not _auto_merge._live_cards(Path("registry"))
    wrong = signed.model_copy(update={"action_class": "edit_in_checkout"})
    install(_auto_merge.MergeCard(wrong, "owner/repo"))
    assert not _auto_merge._live_cards(Path("registry"))
    expired = signed.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(seconds=1)})
    install(_auto_merge.MergeCard(expired, "owner/repo"))
    assert not _auto_merge._live_cards(Path("registry"))
    install(active, revoked=True)
    assert not _auto_merge._live_cards(Path("registry"))
