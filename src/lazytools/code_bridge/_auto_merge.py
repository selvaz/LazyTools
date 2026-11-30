"""Owner-authorized automatic pull-request merging for the dispatcher."""

from __future__ import annotations

import fnmatch
import hashlib
import json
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
from lazytools.code_bridge._independent_review import REVIEW_MARKER
from lazytools.code_bridge._independent_review import verdict as parse_verdict
from lazytools.projects.task_store import transaction

MERGE_ACTION = "merge"
MERGE_CARDS_KEY = "code-bridge:merge-cards"
MERGE_TIERS: dict[str, CardTier] = {MERGE_ACTION: "sensitive"}
MERGE_GATE_TIMEOUT_SECONDS = 300


@dataclass(frozen=True)
class MergeCard:
    card: ApprovalCard
    repo: str
    base: str | None = None
    max_changed_lines: int | None = None
    forbidden_paths: tuple[str, ...] = ()
    gate: tuple[str, ...] = ()

    @classmethod
    def from_record(cls, value: dict[str, Any]) -> MergeCard:
        return cls(card=ApprovalCard.model_validate(value["card"]), repo=str(value["repo"]).casefold(),
                   base=value.get("base"), max_changed_lines=value.get("max_changed_lines"),
                   forbidden_paths=tuple(value.get("forbidden_paths", ())),
                   gate=tuple(value.get("gate", ())))


def _scope(record: MergeCard) -> dict[str, Any]:
    return {"repo": record.repo, "base": record.base,
            "max_changed_lines": record.max_changed_lines,
            "forbidden_paths": list(record.forbidden_paths), "gate": list(record.gate)}


def _scope_digest(record: MergeCard) -> str:
    payload = json.dumps(_scope(record), sort_keys=True, separators=(",", ":"))
    return "merge-scope-sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def issue(path: Path, *, repo: str, base: str | None = None,
          max_changed_lines: int | None = None, forbidden_paths: tuple[str, ...] = (),
          expires_at: datetime | None = None, gate: tuple[str, ...] = ()) -> MergeCard:
    """Issue a merge card through the existing owner-authenticated card registry."""
    if max_changed_lines is not None and max_changed_lines < 0:
        raise ValueError("max changed lines must be nonnegative")
    credential = _credentials.load(path)
    _credentials.require_outside_checkout(path)
    with transaction(path, write=True) as store:
        queue = ApprovalQueue(cast(Store, store), action_tiers=MERGE_TIERS)
        queue._require_owner(credential)
        scope = MergeCard(ApprovalCard(card_id="pending", action_class=MERGE_ACTION, tier="sensitive",
                                       matcher=CardMatcher(command=("gh", "pr", "merge"), network="on")),
                          repo.casefold(), base, max_changed_lines, forbidden_paths, gate)
        card = queue.issue_card(credential=credential, action_class=MERGE_ACTION, tier="sensitive",
                                matcher=CardMatcher(command=("gh", "pr", "merge"),
                                                    arguments=(_scope_digest(scope),), network="on"),
                                expires_at=expires_at, transferable=False)
        result = MergeCard(card, repo.casefold(), base, max_changed_lines, forbidden_paths, gate)
        records = list(store.read(MERGE_CARDS_KEY) or [])
        records.append({"card": card.model_dump(mode="json"), "repo": result.repo, "base": base,
                        "max_changed_lines": max_changed_lines, "forbidden_paths": list(forbidden_paths),
                        "gate": list(gate)})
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
                and record.card.action_class == MERGE_ACTION and record.card.tier == "sensitive"
                and record.card.matcher.arguments == (_scope_digest(record),)
                and state.live(record.card, now)]


def _reviewed(cwd: Path, comments: list[dict[str, Any]], head: str) -> bool:
    login = _gh(cwd, "api", "user", "--jq", ".login").strip().casefold()
    matching: list[tuple[str, str]] = []
    for comment in comments:
        body = str(comment.get("body", ""))
        author = str((comment.get("author") or {}).get("login", "")).casefold()
        association = str(comment.get("authorAssociation", "")).upper()
        if (not body.splitlines() or body.splitlines()[0].strip() != REVIEW_MARKER
                or author != login or association not in {"OWNER", "MEMBER", "COLLABORATOR"}):
            continue
        if not any(line.strip().casefold() == f"head: {head}".casefold()
                   for line in body.splitlines()):
            continue
        try:
            matching.append((str(comment.get("createdAt", "")), parse_verdict(body)))
        except RuntimeError:
            continue
    return bool(matching) and max(matching)[1] == "no-blocking"


def _changed_paths(cwd: Path, repo: str, pr: int, expected: int) -> list[str]:
    pages = json.loads(_gh(cwd, "api", "--paginate", "--slurp",
                           f"repos/{repo}/pulls/{pr}/files?per_page=100"))
    files = [item for page in pages for item in page]
    if len(files) != expected:
        raise RuntimeError(f"changed file count mismatch: expected {expected}, received {len(files)}")
    return [str(path) for item in files
            for path in (item.get("filename"), item.get("previous_filename")) if path]


def attempt(cwd: Path, pr: int, registry: Path | None, *, reviewed_head: str | None = None,
            review_verdict: str | None = None) -> tuple[bool, str, str | None]:
    """Merge *pr* if its current GitHub state and a live owner card allow it."""
    if registry is None or not registry.is_file():
        return False, "no merge card registry", None
    repo_data = json.loads(_gh(cwd, "repo", "view", "--json", "nameWithOwner,defaultBranchRef"))
    repo = str(repo_data["nameWithOwner"]).casefold()
    default_base = repo_data["defaultBranchRef"]["name"]
    data = json.loads(_gh(cwd, "pr", "view", str(pr), "--json",
                          "headRefOid,baseRefName,changedFiles,additions,deletions,comments,statusCheckRollup"))
    head, base = str(data["headRefOid"]), str(data["baseRefName"])
    reviewed = (reviewed_head == head and review_verdict == "no-blocking"
                if reviewed_head is not None or review_verdict is not None
                else _reviewed(cwd, data.get("comments") or [], head))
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
    try:
        paths = _changed_paths(cwd, repo, pr, int(data.get("changedFiles") or 0))
    except (RuntimeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return False, f"could not verify changed files: {exc}", head
    changed = int(data.get("additions") or 0) + int(data.get("deletions") or 0)
    card = next((candidate for candidate in cards
                 if (candidate.max_changed_lines is None or changed <= candidate.max_changed_lines)
                 and not any(fnmatch.fnmatch(path, pattern) for path in paths
                             for pattern in candidate.forbidden_paths)), None)
    if card is None:
        return False, "merge card change limits do not match", head
    if card.gate:
        try:
            checked = subprocess.run((*card.gate, repo, str(pr)), cwd=registry.parent, check=False,
                                     timeout=MERGE_GATE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return False, "repository merge gate timed out", head
        except OSError as exc:
            return False, f"repository merge gate could not run: {exc}", head
        if checked.returncode:
            return False, "repository merge gate refused", head
    if card not in _live_cards(registry):
        return False, "selected merge card is no longer live", head
    _gh(cwd, "pr", "merge", str(pr), "--merge", "--match-head-commit", head)
    return True, card.card.card_id, head
