"""Normalize engine-reported usage for durable code-bridge job records."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _integer(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


@dataclass
class ClaudeUsage:
    """Collect one Claude job without counting streamed message revisions twice."""

    tokens: dict[str, int] = field(default_factory=dict)
    total_cost_usd: float | None = None
    _responses: dict[str, dict[str, int]] = field(default_factory=dict)
    _finalized_responses: set[str] = field(default_factory=set)
    _final_output_tokens: int = 0

    def record(self, message: Any) -> None:
        kind = type(message).__name__
        values = getattr(message, "usage", None)
        usage = values if isinstance(values, dict) else {}
        if kind == "AssistantMessage":
            response_id = getattr(message, "message_id", None)
            # Old SDKs did not expose an id. Such events are distinct responses;
            # current SDK revisions of one response share their message id.
            key = str(response_id) if response_id is not None else f"event:{len(self._responses)}"
            self._responses[key] = {
                "input_tokens": _integer(usage.get("input_tokens")),
                "cache_creation_input_tokens": _integer(usage.get("cache_creation_input_tokens")),
                "cache_read_input_tokens": _integer(usage.get("cache_read_input_tokens")),
                "output_tokens": _integer(usage.get("output_tokens")),
            }
            self._rebuild_tokens()
        elif kind == "ResultMessage":
            # Result usage is authoritative for output, which can still grow
            # after the last streamed AssistantMessage. Each result covers
            # one SDK query, so continuations must add rather than replace it.
            final_output = _integer(usage.get("output_tokens"))
            if final_output or "output_tokens" in usage:
                self._final_output_tokens += final_output
                self._finalized_responses.update(self._responses)
                self._rebuild_tokens()
        raw_cost = getattr(message, "total_cost_usd", None)
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost >= 0:
            self.total_cost_usd = float(raw_cost)

    def _rebuild_tokens(self) -> None:
        self.tokens = {}
        for response in self._responses.values():
            add_usage(self.tokens, response)
        pending_output = sum(
            response["output_tokens"]
            for key, response in self._responses.items()
            if key not in self._finalized_responses
        )
        self.tokens["output_tokens"] = self._final_output_tokens + pending_output



def _codex_rollout_records(codex_home: Path, thread_id: str) -> list[dict[str, Any]]:
    """Read the newest durable rollout for ``thread_id``."""
    candidates = list((codex_home / "sessions").rglob(f"*{thread_id}*.jsonl"))
    candidates.extend(codex_home.glob(f"codex-*/sessions/**/*{thread_id}*.jsonl"))
    if not candidates:
        return []
    try:
        path = max(candidates, key=lambda candidate: candidate.stat().st_mtime)
    except OSError:
        return []
    try:
        with path.open(encoding="utf-8") as lines:
            records = [json.loads(line) for line in lines if line.strip()]
    except (OSError, ValueError):
        return []
    return [record for record in records if isinstance(record, dict)]


def codex_turn_count(codex_home: Path, thread_id: str) -> int:
    """Return the number of turns started in a Codex rollout."""
    return len(_codex_turn_boundaries(_codex_rollout_records(codex_home, thread_id)))


def _codex_turn_boundaries(records: list[dict[str, Any]]) -> list[int]:
    """Locate turn boundaries across current and legacy rollout formats."""
    task_starts = [
        index
        for index, record in enumerate(records)
        if record.get("type") == "event_msg"
        and isinstance(record.get("payload"), dict)
        and record["payload"].get("type") == "task_started"
    ]
    if task_starts:
        return task_starts
    return [
        index for index, record in enumerate(records) if record.get("type") == "turn_context"
    ]


def codex_reasoning_tokens(
    codex_home: Path, thread_id: str, *, after_turn: int | None = None,
) -> int:
    """Read reasoning used by the current turn, or by turns after a snapshot.

    Codex writes a cumulative counter to the thread rollout. Subtracting the
    counter immediately before the relevant turn boundary isolates this
    invocation. Current rollouts use ``task_started``; legacy rollouts use
    ``turn_context``. A current rollout's compaction context is therefore not
    mistaken for a new usage boundary.
    """
    records = _codex_rollout_records(codex_home, thread_id)
    turn_boundaries = _codex_turn_boundaries(records)
    if after_turn is not None:
        if len(turn_boundaries) <= after_turn:
            return 0
        turn_start = turn_boundaries[after_turn]
    else:
        turn_start = turn_boundaries[-1] if turn_boundaries else 0
    baseline = latest = 0
    seen_final_turn = False
    for index, record in enumerate(records):
        payload = record.get("payload") if isinstance(record, dict) else None
        info = payload.get("info") if isinstance(payload, dict) and payload.get("type") == "token_count" else None
        total = info.get("total_token_usage") if isinstance(info, dict) else None
        if not isinstance(total, dict):
            continue
        value = _integer(total.get("reasoning_output_tokens"))
        if index < turn_start:
            baseline = value
        else:
            seen_final_turn = True
            latest = value
    return max(latest - baseline, 0) if seen_final_turn else 0


def envelope_usage(engine: str, metadata: Any) -> dict[str, int]:
    """Read one turn's engine totals from its LazyBridge envelope metadata."""
    if engine == "claude":
        return {
            "input_tokens": _integer(getattr(metadata, "input_tokens", 0)),
            "cache_creation_input_tokens": _integer(getattr(metadata, "cache_creation_input_tokens", 0)),
            "cache_read_input_tokens": _integer(getattr(metadata, "cache_read_input_tokens", 0)),
            "output_tokens": _integer(getattr(metadata, "output_tokens", 0)),
        }
    return {
        "input_tokens": _integer(getattr(metadata, "input_tokens", 0)),
        "cached_input_tokens": _integer(getattr(metadata, "cache_read_input_tokens", 0)),
        "output_tokens": _integer(getattr(metadata, "output_tokens", 0)),
        "reasoning_tokens": _integer(getattr(metadata, "reasoning_tokens", 0)),
    }


def add_usage(total: dict[str, int], usage: dict[str, int]) -> None:
    for name, value in usage.items():
        total[name] = total.get(name, 0) + value


__all__ = ["ClaudeUsage", "add_usage", "codex_reasoning_tokens", "codex_turn_count", "envelope_usage"]
