"""Registry selection and lifecycle for native bridge approvals."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Never, cast
from uuid import uuid4

from lazybridge import Store
from lazybridge.engines.coding import ApprovalRequest
from lazybridge.ext.approval import (
    DEFAULT_PREFIX,
    ApprovalQueue,
    ApprovalTarget,
    ApprovalTicket,
    CardApproval,
    ExecutorContext,
    TypedApprovalRequest,
    redact_approval_payload,
)
from lazybridge.policy import policy_scope

from lazytools.code_bridge import _coder, _coder_actions, _credentials, _store
from lazytools.connectors.projects.tools import _resolve_store_db
from lazytools.projects.task_store import transaction

_SOURCE = "code-bridge"
DB_ENV_VAR = "LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB"
_CARD_AUDIT = "code-bridge:card-request:"
_CEO_DECIDED = "ceo_decided"
_request: ContextVar[ApprovalRequest] = ContextVar("bridge_approval_request")


@dataclass(frozen=True)
class WaitOutcome:
    status: Literal["rejected", "expired", "closed", "auto_denied"]
    actor: str | None = None
    reason: str | None = None
    ceo: bool = False


@dataclass
class _WaitOutcomeBox:
    value: WaitOutcome | None = None


_wait_outcome: ContextVar[_WaitOutcomeBox | None] = ContextVar(
    "bridge_wait_outcome", default=None
)


def isolated_path(db_path: Path | None, registry_db: Path | None) -> Path | None:
    """Resolve a registry override or derive a sibling for an explicit custom job store."""
    if registry_db is not None:
        return registry_db.expanduser().resolve()
    if override := os.environ.get(DB_ENV_VAR):
        return Path(override).expanduser().resolve()
    if db_path is not None:
        path = db_path.expanduser().resolve()
        if path != _store.default_db_path().resolve():
            return path.with_name(f"{path.stem}.registry.sqlite")
    return None


def _registry_path(projects_db: str | None = None) -> Path | None:
    if override := os.environ.get(DB_ENV_VAR):
        return Path(override).expanduser().resolve()
    configured = _resolve_store_db(projects_db)
    if configured == ":memory:":
        return None
    return Path(configured or Path.home() / ".lazytools" / "projects.sqlite").expanduser().resolve()


def registry_store(registry_db: Path | None = None, *, projects_db: str | None = None) -> Store:
    path = registry_db if registry_db is not None else _registry_path(projects_db)
    if path is None:
        raise ValueError("The bridge approval registry must be persistent")
    path.parent.mkdir(parents=True, exist_ok=True)
    return Store(db=str(path))


def is_bridge_ticket(ticket: ApprovalTicket) -> bool:
    return ticket.request is not None and ticket.request.payload.get("registry") == _SOURCE


def _operator_ticket(ticket: ApprovalTicket) -> bool:
    return ticket.request is not None and ticket.request.payload.get("registry") in {_SOURCE, "mcp-code"}


def job_ref(ticket: ApprovalTicket) -> str:
    if ticket.request is not None:
        return str(ticket.request.payload.get("job_ref") or "")
    return ticket.task_id


def _filing_reason(request: ApprovalRequest) -> str:
    reason = request.arguments.get("reason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    return f"Bridge policy requires operator approval for {request.name}."


def recorded_path(job: dict[str, Any]) -> Path | None:
    path = job.get("registry_db")
    return Path(path) if isinstance(path, str) and path else None


class OwnerDecisionRequired(ValueError):
    """The owner's live policy does not delegate this approval to the CEO."""


class _NoMatchingCard(Exception):
    """The card queue reached its ticket fallback."""


class _CardOnlyQueue(ApprovalQueue):
    def _write_ticket(self, ticket: ApprovalTicket) -> Never:
        # Use the normal queue's live card checks and stop before persisting a ticket.
        raise _NoMatchingCard


def _ceo_reason(verdict: str, mode: str, delegated: bool, ticket_class: str, reason: str | None) -> str:
    if verdict == "approved" and not delegated:
        raise OwnerDecisionRequired(
            f"owner decision required (class {ticket_class} is not delegated to the CEO in {mode} mode)"
        )
    record = f"actor=ceo mode={mode} class={ticket_class}"
    return f"{record}: {reason}" if reason else record


class Registry:
    def __init__(self, job_store: Any, registry_db: Path | None = None) -> None:
        self._store: Store | None = None
        self.path = registry_db if registry_db is not None else _registry_path()
        # A worker started by an older bridge can still be waiting here.
        self.legacy = _store.build_approval_queue(job_store)
        self.job_store = job_store

    @classmethod
    def for_job(cls, store: Any, job_id: str, registry_db: Path | None = None) -> Registry:
        return cls(store, recorded_path(_store.read_meta(store, job_id) or {}) or registry_db)

    @property
    def queue(self) -> ApprovalQueue:
        """Open the registry for a worker filing or consuming its own tickets."""
        return self.card_queue()

    def card_queue(self, queue_type: type[ApprovalQueue] = ApprovalQueue) -> ApprovalQueue:
        return queue_type(self._open_store(), action_tiers=_coder.TIERS)

    def _open_store(self) -> Store:
        if self._store is None:
            if self.path is None:
                raise ValueError("The bridge approval registry must be persistent")
            self._store = registry_store(self.path)
        return self._store

    def _existing_store(self) -> Store | None:
        if self._store is None and self.path is not None and self.path.is_file():
            self._store = Store(db=str(self.path))
        return self._store

    def pending(self) -> list[ApprovalTicket]:
        store = self._existing_store()
        current = [] if store is None else [
            t for t in ApprovalQueue(store).list_pending_tickets(limit=sys.maxsize) if _operator_ticket(t)
        ]
        return sorted([*current, *self.legacy.list_pending_tickets()], key=lambda t: t.created_at)

    def inspect(self, approval_id: str) -> ApprovalTicket | None:
        store = self._existing_store()
        ticket = ApprovalQueue(store).get_ticket(approval_id) if store is not None else None
        if ticket is not None and _operator_ticket(ticket):
            return ticket
        return self.legacy.get_ticket(approval_id)

    def decide(
        self, ticket: ApprovalTicket, verdict: Literal["approved", "rejected"], actor: str, reason: str | None,
        *, ceo: bool = False,
    ) -> bool:
        """Decide a pending ticket; with ``ceo``, as the CEO under the owner's live policy.

        A CEO decision records actor, mode and class with the reason. A CEO approval needs the
        ticket's class delegated in the current mode and backed by a live owner card; that is
        read in the same write transaction that records the decision, so an owner revocation or
        mode change committed first always wins. A refusal raises OwnerDecisionRequired.
        """
        payload = ticket.request.payload if ticket.request else {}
        ticket_class = str(payload.get("ticket_class") or "unknown")
        if _operator_ticket(ticket):
            if self.path is None or not self.path.is_file() or ticket.status != "pending":
                return False
            credential = _credentials.load(self.path)
            with transaction(self.path, write=True) as store:
                queue = ApprovalQueue(cast(Store, store))
                approver = queue._authenticated_approver(credential)
                if approver is None or approver.actor != "owner" or "owner" not in approver.roles:
                    raise ValueError("Invalid owner approver credential for this registry")
                if ceo:
                    segment_classes = payload.get("segment_ticket_classes")
                    if verdict == "approved" and segment_classes:
                        # Recheck every class if the owner changed the mode, preset or cards after filing.
                        mode, classes = _coder.ceo_delegation(store)
                        held = next((kind for kind in (ticket_class, *segment_classes) if kind not in classes), None)
                        reason = _ceo_reason(verdict, mode, held is None, held or ticket_class, reason)
                    else:
                        mode, delegated = _coder.ceo_authority(store, ticket_class)
                        reason = _ceo_reason(verdict, mode, delegated, ticket_class, reason)
                decided = queue.decide_typed_ticket(
                    ticket.approval_id, credential=credential, verdict=verdict, reason=reason,
                )
                if decided and ceo:
                    key = queue._key(ticket.approval_id)
                    current = ApprovalTicket.model_validate(store.read(key))
                    assert current.request is not None
                    request = current.request.model_copy(
                        update={"payload": {**current.request.payload, _CEO_DECIDED: True}}
                    )
                    store.write(
                        key,
                        current.model_copy(update={"request": request}).model_dump(mode="json"),
                    )
                return decided
        if ceo:
            # Legacy tickets live in the job store and carry no class, so the CEO can only reject them.
            mode, _ = _coder.ceo_may_approve(self.path, ticket_class)
            actor, reason = "ceo", _ceo_reason(verdict, mode, False, ticket_class, reason)
        if verdict == "approved":
            return bool(self.legacy.approve_ticket(ticket.approval_id, actor=actor, channel="cli"))
        return bool(self.legacy.reject_ticket(ticket.approval_id, actor=actor, channel="cli", reason=reason or "rejected"))

    def ceo_decided(self, approval_id: str) -> bool:
        """Return whether a typed ticket was resolved through CEO delegation."""
        ticket = self.queue.get_ticket(approval_id)
        return bool(
            ticket is not None
            and ticket.request is not None
            and ticket.request.payload.get(_CEO_DECIDED) is True
        )

    def initialize_credential(self, *, replace: bool = False) -> bool:
        if self.path is None:
            raise ValueError("The bridge approval registry must be persistent")
        with registry_store(self.path) as store:
            return _credentials.initialize(
                self.path, ApprovalQueue(store, allow_credential_issuance=True), replace=replace,
            )

    def copy_coder_hand(
        self, job_id: str, task_id: str, cwd: Path, temp: Path | None, expires: datetime, *, network: str,
    ) -> _coder.Hand | None:
        store = self._existing_store()
        if store is None:
            return None
        # Only a writer copying cards needs this: the job could otherwise edit its own owner state.
        assert self.path is not None
        if self.path.resolve().is_relative_to(cwd.resolve()):
            raise ValueError("The approval registry must be outside the job checkout")

        def remember(card_id: str) -> None:
            meta = _store.read_meta(self.job_store, job_id) or {}
            assert self.path is not None
            meta["registry_db"] = str(self.path)
            meta["coder_card_ids"] = [*meta.get("coder_card_ids", []), card_id]
            try:
                _store.write_meta(self.job_store, job_id, meta)
            except Exception:
                self.queue.revoke_card(card_id, credential=_credentials.load(self.path))
                raise

        return _coder.copy_for_job(store, self.queue, cwd, temp, task_id, expires, remember, network=network)

    def revoke_coder_hand(self, job_id: str) -> None:
        meta = _store.read_meta(self.job_store, job_id) or {}
        ids = meta.get("coder_card_ids", [])
        if not ids or meta.get("coder_cards_revoked"):
            return
        assert self.path is not None
        credential = _credentials.load(self.path)
        for card_id in ids:
            self.queue.revoke_card(card_id, credential=credential)
        meta["coder_cards_revoked"] = True
        _store.write_meta(self.job_store, job_id, meta)

    def card_audit(self, job: dict[str, Any]) -> list[dict[str, Any]]:
        ids = set(job.get("coder_card_ids", []))
        store = self._existing_store() if ids else None
        if store is None:
            return []
        return [
            {**self.job_store.read(_CARD_AUDIT + receipt.request_digest, {}), **receipt.model_dump(mode="json")}
            for receipt in ApprovalQueue(store).list_card_approvals() if receipt.card_id in ids
        ]

    def open_for_job(self, job_id: str) -> list[ApprovalTicket]:
        store = self._existing_store()
        current = [] if store is None else [
            ticket for key, raw in store.items(prefix=DEFAULT_PREFIX)
            if isinstance(raw, dict) and raw.get("status") == "pending"
            and isinstance(raw.get("request"), dict)
            and raw["request"].get("payload", {}).get("job_ref") == job_id
            and (ticket := ApprovalQueue(store).get_ticket(key.removeprefix(DEFAULT_PREFIX))) is not None
            and is_bridge_ticket(ticket) and job_ref(ticket) == job_id
        ]
        return [
            *current,
            *(ApprovalTicket.model_validate(raw) for _, raw in self.job_store.items(prefix=_store.APPROVAL_PREFIX)
              if isinstance(raw, dict) and raw.get("task_id") == job_id and raw.get("status") == "pending"),
        ]

    def close(self, ticket: ApprovalTicket, reason: str) -> None:
        if is_bridge_ticket(ticket):
            # Typed tickets cannot be rejected without an owner credential.
            # Expiring one before its deadline is our durable "closed" marker;
            # ApprovalChannel distinguishes that from a real TTL expiry.
            self.queue.expire_ticket(ticket.approval_id)
        elif not self.legacy.reject_ticket(ticket.approval_id, actor="bridge-cleanup", channel="cli", reason=reason):
            self.legacy.expire_ticket(ticket.approval_id)

    def compound_ticket_class(self, kinds: tuple[str, ...]) -> str:
        self._open_store()
        with transaction(self.path) as store:
            _, delegated = _coder.ceo_delegation(store)
        # Owner decisions take precedence, then retain the existing class and segment order.
        return max(kinds, key=lambda kind: (
            kind not in delegated, kind in _coder_actions.OWNER_CLASSES, _coder.TIERS.get(kind) == "sensitive",
        ))


@dataclass
class ApprovalChannel:
    registry: Registry
    job_id: str
    policy_revision: str
    policy_digest: str
    ttl: timedelta
    poll: float
    on_waiting: Callable[[], None]
    on_resumed: Callable[[], None]
    validate: Callable[[], None]
    task_id: str | None = None
    actor: str = "local-bridge"
    attempt: int = 1
    fenced_consume: Callable[[str, str, ExecutorContext], bool] | None = None
    hand: _coder.Hand | None = None
    fenced_queue: Callable[[type[ApprovalQueue]], AbstractContextManager[ApprovalQueue]] | None = None
    accepting: bool = True
    name: str = "projects-registry"
    auto: bool = False
    workspace: _coder_actions.Workspace | None = None

    @staticmethod
    def _record_outcome(outcome: WaitOutcome) -> None:
        box = _wait_outcome.get()
        if box is not None:
            box.value = outcome

    @contextmanager
    def bind(self, request: ApprovalRequest) -> Iterator[None]:
        token = _request.set(request)
        try:
            yield
        finally:
            _request.reset(token)

    def _submit(self, request: ApprovalRequest, prompt: str) -> tuple[ApprovalTicket, ExecutorContext] | CardApproval | None:
        workspace = self.hand.workspace if self.hand else self.workspace
        segments = _coder_actions.compound_requests(request, workspace.cwd) if workspace else None
        if segments is None:
            return self._submit_one(request, prompt, workspace=workspace)
        assert workspace is not None
        kinds = tuple(workspace.classify(segment) for segment in segments)
        classified = list(zip(segments, kinds, strict=True))
        if self.auto and "unknown" in kinds:
            # Check unknown segments before spending cards on classified segments.
            classified.sort(key=lambda pair: pair[1] != "unknown")
        decision = None
        for segment, kind in classified:
            decision = self._submit_one(segment, prompt, kind=kind, ticket_request=request, segment_classes=kinds)
            if not isinstance(decision, CardApproval):
                return decision
        assert decision is not None
        return decision

    def _submit_one(
        self, request: ApprovalRequest, prompt: str, *, ticket_request: ApprovalRequest | None = None,
        segment_classes: tuple[str, ...] = (), kind: str | None = None, workspace: _coder_actions.Workspace | None = None,
    ) -> tuple[ApprovalTicket, ExecutorContext] | CardApproval | None:
        self.validate()
        hand = self.hand
        selection = hand.selection if hand else None
        if kind is None:
            kind = workspace.classify(request) if workspace else "unknown"
        cards_only = self.auto and (kind == "unknown" or "unknown" in segment_classes)
        card_class = kind if selection else _coder.ACTION
        action = None
        policy = None
        # The job's own authority decides first; probes may reach the network.
        if hand and hand.admits(request, kind):
            scoped = hand.workspace.action(request, ticket_kind=kind if selection else None)
            if scoped is not None:
                root, action = scoped
                policy = hand.policies[root]
                if kind == "checks_in_checkout" and any("%" in arg for arg in action.argv):
                    # Workspace checked the full argv. LazyBridge refuses percent tokens,
                    # so match only cards that already grant the whole Git subcommand.
                    # Exact-argument cards must never match the shortened argv.
                    prefix = action.argv[:2]
                    cards = tuple(
                        card for card in policy.approval_cards
                        if card.action_class == card_class and card.matcher.command == prefix
                        and card.matcher.arguments is None
                    )
                    policy = replace(policy, approval_cards=cards)
                    action = action.model_copy(update={"argv": prefix}) if cards else None
        target = ApprovalTarget(path=request.cwd if action is None else None)
        typed = TypedApprovalRequest.create(
            task_id=self.task_id or self.job_id, attempt=self.attempt, requested_by=self.actor,
            action="native_" + request.kind, target=target, policy_revision=self.policy_revision,
            tier=_coder.TIERS[card_class] if action else None, action_class=card_class if action else None,
            card_action=action,
            payload={
                "registry": _SOURCE, "job_ref": self.job_id, "invocation_id": uuid4().hex,
                "policy_digest": self.policy_digest, "provider": request.provider, "tool": request.name,
                "arguments": dict(request.arguments), "rule_id": None, "ticket_class": kind,
                "reason": _filing_reason(request),
            },
        )
        if action is not None and policy is not None:
            mode = selection.mode if selection else "supervised"
            reason = (
                f"Matched an owner card for {kind} in the {selection.preset} preset"
                if selection else "Matched an owner card in the coder hand"
            )
            self.registry.job_store.write(_CARD_AUDIT + typed.digest, redact_approval_payload({
                "tool": request.name, "command": request.arguments.get("command"),
                "cwd": request.cwd, "paths": [str(path) for path in action.paths],
                "mode": mode, "ticket_class": kind, "reason": reason,
            }))
            queue_type = _CardOnlyQueue if cards_only else ApprovalQueue
            try:
                with (
                    self.fenced_queue(queue_type) if self.fenced_queue
                    else nullcontext(self.registry.card_queue(queue_type)) as queue,
                    policy_scope(policy, approval_actor=self.actor) as requester,
                ):
                    assert requester is not None
                    decision = queue.submit_typed_request(typed, requester=requester, prompt=prompt, ttl=self.ttl)
            except _NoMatchingCard:
                return None
            if isinstance(decision, CardApproval):
                return decision
            ticket = decision
        else:
            ticket = None
        if cards_only:
            return None
        if ticket_request is not None:
            if ticket is not None:
                self.registry.close(ticket, "Compound command requires a single ticket")
            ticket_kind = self.registry.compound_ticket_class(segment_classes)
            target = ApprovalTarget(path=ticket_request.cwd)
            typed = TypedApprovalRequest.create(
                task_id=self.task_id or self.job_id, attempt=self.attempt, requested_by=self.actor,
                action="native_" + ticket_request.kind, target=target, policy_revision=self.policy_revision,
                payload={
                    "registry": _SOURCE, "job_ref": self.job_id, "invocation_id": uuid4().hex,
                    "policy_digest": self.policy_digest, "provider": ticket_request.provider, "tool": ticket_request.name,
                    "arguments": dict(ticket_request.arguments), "rule_id": None, "ticket_class": ticket_kind,
                    "segment_ticket_classes": segment_classes,
                    "reason": _filing_reason(ticket_request),
                },
            )
            ticket = None
        if ticket is None:
            ticket = self.registry.queue.create_typed_ticket(typed, prompt=prompt, ttl=self.ttl, operator_only=True)
        try:
            meta = _store.read_meta(self.registry.job_store, self.job_id) or {}
            meta["registry_ticket_ids"] = [*meta.get("registry_ticket_ids", []), ticket.approval_id]
            _store.write_meta(self.registry.job_store, self.job_id, meta)
        except Exception:
            self.registry.close(ticket, "Job could not record the approval ID")
            raise
        executor = ExecutorContext(
            actor=self.actor, task_id=typed.task_id, attempt=typed.attempt, target=target,
            policy_revision=self.policy_revision, digest=typed.digest,
        )
        return ticket, executor

    def _consume(self, ticket: ApprovalTicket, executor: ExecutorContext) -> bool:
        if not self.accepting:
            return False
        self.validate()
        if self.fenced_consume is not None:
            return self.fenced_consume(self.job_id, ticket.approval_id, executor)
        return self.registry.queue.consume_typed_ticket(ticket.approval_id, executor=executor)

    async def ask(self, prompt: str) -> bool:
        if not self.accepting:
            self._record_outcome(WaitOutcome("closed"))
            return False
        decision = self._submit(_request.get(), prompt)
        if isinstance(decision, CardApproval):
            return True
        if decision is None:
            self._record_outcome(WaitOutcome("auto_denied"))
            return False
        ticket, executor = decision
        try:
            self.on_waiting()
            while self.accepting:
                current = self.registry.queue.get_ticket(ticket.approval_id)
                if current is None:
                    self._record_outcome(WaitOutcome("closed"))
                    return False
                if current.status == "approved":
                    consumed = self._consume(ticket, executor)
                    if not consumed:
                        self._record_outcome(WaitOutcome("closed"))
                    return consumed
                if current.status == "rejected":
                    reason = current.decision.reason if current.decision else current.reason
                    ceo = current.actor == "ceo" or self.registry.ceo_decided(ticket.approval_id)
                    self._record_outcome(WaitOutcome("rejected", current.actor, reason, ceo))
                    return False
                if current.status != "pending":
                    self._record_outcome(
                        WaitOutcome(
                            "expired"
                            if current.status == "expired" and current.expires_at <= datetime.now(UTC)
                            else "closed"
                        )
                    )
                    return False
                if current.expires_at <= datetime.now(UTC):
                    self.registry.queue.expire_ticket(ticket.approval_id)
                    self._record_outcome(WaitOutcome("expired"))
                    return False
                await asyncio.sleep(self.poll)
            self._record_outcome(WaitOutcome("closed"))
            return False
        finally:
            self.registry.close(ticket, "Native approval wait ended")
            if self.accepting:
                self.on_resumed()
