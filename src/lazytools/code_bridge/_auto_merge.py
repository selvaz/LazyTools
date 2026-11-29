"""Owner-authorized automatic pull-request merging for the dispatcher."""

from __future__ import annotations

import fnmatch
import json
import shlex
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from lazybridge import Store
from lazybridge.ext.approval import ApprovalQueue
from lazybridge.ext.approval.cards import _CardState
from lazybridge.policy import ApprovalCard, CardMatcher, CardTier

from lazytools.code_bridge import _credentials
from lazytools.projects.task_store import transaction

MERGE_ACTION = "merge"
MERGE_CARDS_KEY = "code-bridge:merge-cards"
MERGE_TIERS: dict[str, CardTier] = {MERGE_ACTION: "sensitive"}


@dataclass(frozen=True)
class MergeCard:
    card: ApprovalCard
    repo: str
    base: str | None = None
    max_changed_lines: int | None = None
    forbidden_paths: tuple[str, ...] = ()

    @classmethod
    def from_record(cls, value: dict[str, Any]) -> MergeCard:
        return cls(card=ApprovalCard.model_validate(value["card"]), repo=str(value["repo"]).casefold(),
                   base=value.get("base"), max_changed_lines=value.get("max_changed_lines"),
                   forbidden_paths=tuple(value.get("forbidden_paths", ())))


def issue(path: Path, *, repo: str, base: str | None = None,
          max_changed_lines: int | None = None, forbidden_paths: tuple[str, ...] = (),
          expires_at: datetime | None = None) -> MergeCard:
    """Issue a merge card through the existing owner-authenticated card registry."""
    if max_changed_lines is not None and max_changed_lines < 0:
        raise ValueError("max changed lines must be nonnegative")
    credential = _credentials.load(path)
    _credentials.require_outside_checkout(path)
    with transaction(path, write=True) as store:
        queue = ApprovalQueue(cast(Store, store), action_tiers=MERGE_TIERS)
        queue._require_owner(credential)
        card = queue.issue_card(credential=credential, action_class=MERGE_ACTION, tier="sensitive",
                                matcher=CardMatcher(command=("gh", "pr", "merge"), network="on"),
                                expires_at=expires_at, transferable=False)
        result = MergeCard(card, repo.casefold(), base, max_changed_lines, forbidden_paths)
        records = list(store.read(MERGE_CARDS_KEY) or [])
        records.append({"card": card.model_dump(mode="json"), "repo": result.repo, "base": base,
                        "max_changed_lines": max_changed_lines, "forbidden_paths": list(forbidden_paths)})
        store.write(MERGE_CARDS_KEY, records)
        return result


def _gh(cwd: Path, *args: str) -> str:
    proc = subprocess.run(("gh", *args), cwd=cwd, text=True, encoding="utf-8", errors="replace",
                          capture_output=True, check=False)
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout).strip() or f"gh exited {proc.returncode}")
    return proc.stdout


def _live_cards(path: Path) -> list[MergeCard]:
    with transaction(path) as store:
        queue = ApprovalQueue(cast(Store, store), action_tiers=MERGE_TIERS)
        raw = store.read(queue._cards._key)
        state = _CardState.model_validate(raw) if raw is not None else _CardState()
        now = datetime.now(UTC)
        return [record for value in (store.read(MERGE_CARDS_KEY) or [])
                if state.cards.get((record := MergeCard.from_record(value)).card.card_id) == record.card
                and state.live(record.card, now)]


def attempt(cwd: Path, pr: int, registry: Path | None) -> tuple[bool, str, str | None]:
    """Merge *pr* if its current GitHub state and a live owner card allow it."""
    if registry is None or not registry.is_file():
        return False, "no merge card registry", None
    repo_data = json.loads(_gh(cwd, "repo", "view", "--json", "nameWithOwner,defaultBranchRef"))
    repo = str(repo_data["nameWithOwner"]).casefold()
    default_base = repo_data["defaultBranchRef"]["name"]
    data = json.loads(_gh(cwd, "pr", "view", str(pr), "--json",
                          "headRefOid,baseRefName,files,additions,deletions,comments,statusCheckRollup"))
    head, base = str(data["headRefOid"]), str(data["baseRefName"])
    reviewed = any(
        "<!-- independent-review v1 -->" in (body := str(comment.get("body", "")))
        and "verdict: no-blocking" in body.casefold()
        and any(line.strip().casefold() == f"head: {head}".casefold() for line in body.splitlines())
        for comment in data.get("comments") or []
    )
    if not reviewed:
        return False, "no no-blocking independent review on current head", head
    checks = data.get("statusCheckRollup") or []
    if not checks:
        return False, "no checks reported", head
    for check in checks:
        state = str(check.get("conclusion") or check.get("state") or check.get("status") or "").upper()
        if state not in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
            return False, f"check not green: {state.lower() or 'pending'}", head
    cards = [card for card in _live_cards(registry)
             if card.repo == repo and (card.base or default_base) == base]
    if not cards:
        return False, "no live merge card matches repo and base", head
    paths = [str(item["path"]) for item in data.get("files") or []]
    changed = int(data.get("additions") or 0) + int(data.get("deletions") or 0)
    card = next((candidate for candidate in cards
                 if (candidate.max_changed_lines is None or changed <= candidate.max_changed_lines)
                 and not any(fnmatch.fnmatch(path, pattern) for path in paths
                             for pattern in candidate.forbidden_paths)), None)
    if card is None:
        return False, "merge card change limits do not match", head
    gate = subprocess.run(("git", "config", "--get", "lazytools.mergeGate"), cwd=cwd,
                          text=True, capture_output=True, check=False)
    if gate.returncode == 0 and gate.stdout.strip():
        checked = subprocess.run((*shlex.split(gate.stdout.strip()), repo, str(pr)), cwd=cwd, check=False)
        if checked.returncode:
            return False, "repository merge gate refused", head
    _gh(cwd, "pr", "merge", str(pr), "--merge", "--match-head-commit", head)
    return True, card.card.card_id, head
