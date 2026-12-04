from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from lazybridge.engines.coding import ApprovalDecision, ApprovalRequest
from lazybridge.ext.approval import ApprovalDecision as TicketDecision
from lazybridge.ext.approval import CardApproval

from lazytools.code_bridge._approvals import RejectionReasonGate
from lazytools.code_bridge._registry import ApprovalChannel


def _request(command: str = "git status") -> ApprovalRequest:
    return ApprovalRequest(provider="claude", kind="tool", name="Bash", arguments={"command": command})


class _Queue:
    def __init__(self, tickets: dict[str, list[Any]]) -> None:
        self.tickets = tickets
        self.expired: list[str] = []

    def get_ticket(self, approval_id: str) -> Any:
        values = self.tickets[approval_id]
        return values.pop(0) if len(values) > 1 else values[0]

    def expire_ticket(self, approval_id: str) -> None:
        self.expired.append(approval_id)


def _channel(ticket: Any, *, consumed: bool = True, ceo_decided: bool = False) -> ApprovalChannel:
    queue = _Queue({ticket.approval_id: [ticket]})
    registry = SimpleNamespace(
        queue=queue,
        close=lambda *_args: None,
        ceo_decided=lambda _approval_id: ceo_decided,
    )
    channel = ApprovalChannel(
        registry,
        "job",
        "revision",
        "digest",
        timedelta(minutes=5),
        0,
        lambda: None,
        lambda: None,
        lambda: None,
    )
    channel._submit = lambda _request, _prompt: (  # type: ignore[method-assign]
        SimpleNamespace(approval_id=ticket.approval_id),
        SimpleNamespace(),
    )
    channel._consume = lambda *_args: consumed  # type: ignore[method-assign]
    return channel


class _AskGate:
    def __init__(self, channel: ApprovalChannel, rendezvous: Any = None) -> None:
        self.channel = channel
        self.rendezvous = rendezvous

    async def __call__(self, request: ApprovalRequest) -> ApprovalDecision:
        with self.channel.bind(request):
            allowed = await self.channel.ask("approve")
        if self.rendezvous is not None:
            await self.rendezvous()
        return ApprovalDecision.allow() if allowed else ApprovalDecision.deny()


def _run(channel: ApprovalChannel, request: ApprovalRequest | None = None) -> ApprovalDecision:
    return asyncio.run(RejectionReasonGate(_AskGate(channel))(request or _request()))


@pytest.mark.parametrize("use_decision", [True, False])
def test_ask_rejection_uses_decision_reason_then_ticket_fallback(use_decision: bool) -> None:
    decision = TicketDecision(
        decider="operator",
        decided_at=datetime.now(UTC),
        verdict="rejected",
        reason="decision reason",
    )
    ticket = SimpleNamespace(
        approval_id="reject",
        status="rejected",
        actor="operator",
        decision=decision if use_decision else None,
        reason="ticket reason",
    )

    result = _run(_channel(ticket))

    expected = "decision reason" if use_decision else "ticket reason"
    assert result.message == f"Rejected by operator: {expected}"


@pytest.mark.parametrize("expired_by_time", [True, False])
def test_ask_reports_expired_by_time_or_status(expired_by_time: bool) -> None:
    ticket = SimpleNamespace(
        approval_id="expired",
        status="pending" if expired_by_time else "expired",
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    channel = _channel(ticket)

    result = _run(channel)

    assert result.message == ("Approval ticket expired without a decision; do not retry the same command")
    if expired_by_time:
        assert channel.registry.queue.expired == ["expired"]


@pytest.mark.parametrize("case", ["consume", "missing"])
def test_failed_consume_and_missing_ticket_are_closed(case: str) -> None:
    ticket = SimpleNamespace(approval_id=case, status="approved", expires_at=datetime.now(UTC) + timedelta(minutes=1))
    channel = _channel(ticket, consumed=False)
    if case == "missing":
        channel.registry.queue.tickets[case] = [None]

    result = _run(channel)

    assert result.action == "deny"
    assert result.message == "Action denied by approval gate"


def test_cleanup_before_deadline_is_closed_not_expired() -> None:
    ticket = SimpleNamespace(
        approval_id="cleanup", status="expired", expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )

    result = _run(_channel(ticket))

    assert result.message == "Action denied by approval gate"


def test_rejection_redacts_actor_and_secret_reason_and_truncates() -> None:
    ticket = SimpleNamespace(
        approval_id="secret",
        status="rejected",
        actor="token=actor-secret-value",
        decision=None,
        reason="password=hunter2-secret " + "x" * 600,
    )

    result = _run(_channel(ticket))

    assert result.message.startswith("Rejected by token=[redacted]: password=[redacted] ")
    assert "hunter2" not in result.message
    assert len(result.message.removeprefix("Rejected by token=[redacted]: ")) == 500


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (
            "actor=ceo mode=supervised class=push_branch: explain the change",
            "Rejected by ceo: explain the change",
        ),
        (
            "actor=ceo mode=supervised class=push_branch: explain the change\nwith context",
            "Rejected by ceo: explain the change\nwith context",
        ),
        (
            "actor=ceo mode=supervised class=push_branch",
            "Rejected by ceo: ticket rejected without a reason",
        ),
    ],
)
def test_ceo_audit_prefix_is_not_shown_to_agent(reason: str, expected: str) -> None:
    ticket = SimpleNamespace(
        approval_id="ceo",
        status="rejected",
        actor="ceo",
        decision=None,
        reason=reason,
    )

    result = _run(_channel(ticket, ceo_decided=True))

    assert result.message == expected


def test_non_ceo_audit_shaped_reason_is_not_parsed() -> None:
    reason = "actor=ceo mode=supervised class=push_branch: explain the change"
    ticket = SimpleNamespace(
        approval_id="operator", status="rejected", actor="owner", decision=None, reason=reason,
    )

    result = _run(_channel(ticket))

    assert result.message == f"Rejected by owner: {reason}"


def test_concurrent_gate_calls_keep_their_own_outcomes() -> None:
    expires = datetime.now(UTC) + timedelta(minutes=1)
    pending_one = SimpleNamespace(approval_id="r1", status="pending", expires_at=expires)
    pending_two = SimpleNamespace(approval_id="r2", status="pending", expires_at=expires)
    rejected_one = SimpleNamespace(approval_id="r1", status="rejected", actor="operator", decision=None, reason="R1")
    rejected_two = SimpleNamespace(approval_id="r2", status="rejected", actor="operator", decision=None, reason="R2")
    queue = _Queue(
        {
            "r1": [pending_one, pending_one, pending_one, rejected_one],
            "r2": [pending_two, rejected_two],
        }
    )
    registry = SimpleNamespace(
        queue=queue, close=lambda *_args: None, ceo_decided=lambda _approval_id: False,
    )
    channel = ApprovalChannel(
        registry,
        "job",
        "revision",
        "digest",
        timedelta(minutes=5),
        0.001,
        lambda: None,
        lambda: None,
        lambda: None,
    )

    def submit(request: ApprovalRequest, _prompt: str) -> tuple[Any, Any]:
        approval_id = "r1" if request.arguments["command"] == "command one" else "r2"
        return SimpleNamespace(approval_id=approval_id), SimpleNamespace()

    channel._submit = submit  # type: ignore[method-assign]

    async def run_both() -> tuple[ApprovalDecision, ApprovalDecision]:
        both_resolved = asyncio.Event()
        resolved = 0

        async def rendezvous() -> None:
            nonlocal resolved
            resolved += 1
            if resolved == 2:
                both_resolved.set()
            await both_resolved.wait()

        first = RejectionReasonGate(_AskGate(channel, rendezvous))(_request("command one"))
        second = RejectionReasonGate(_AskGate(channel, rendezvous))(_request("command two"))
        one, two = await asyncio.gather(first, second)
        return one, two

    one, two = asyncio.run(run_both())
    # The gate yields after ask, so a channel-level shared outcome field is overwritten by R2
    # before the first wrapper can read R1.
    assert one.message == "Rejected by operator: R1"
    assert two.message == "Rejected by operator: R2"


def test_real_card_approval_still_allows() -> None:
    card = CardApproval(
        card_id="card",
        chain=("owner",),
        task_id="job",
        action="run",
        action_class="checks",
        actor="owner",
        invocation_id="invocation",
        policy_digest="policy",
        request_digest="request",
        approved_at=datetime.now(UTC),
    )
    ticket = SimpleNamespace(approval_id="unused")
    channel = _channel(ticket)
    channel._submit = lambda _request, _prompt: card  # type: ignore[method-assign]

    assert _run(channel).action == "allow"


def test_getattr_refuses_internal_and_dunder_names() -> None:
    wrapper = object.__new__(RejectionReasonGate)
    with pytest.raises(AttributeError):
        wrapper.__getattr__("gate")
    with pytest.raises(AttributeError):
        wrapper.__getattr__("__setstate__")
