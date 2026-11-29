from __future__ import annotations

import asyncio
from dataclasses import dataclass

from lazybridge.engines.coding import ApprovalDecision, ApprovalRequest

from lazytools.code_bridge._approvals import RejectionReasonGate
from lazytools.code_bridge._registry import WaitOutcome


@dataclass
class _Channel:
    last_wait_outcome: WaitOutcome | None = None


class _Gate:
    def __init__(self, outcome: WaitOutcome | None, decision: ApprovalDecision) -> None:
        self.channel = _Channel()
        self.outcome = outcome
        self.decision = decision

    async def __call__(self, request: ApprovalRequest) -> ApprovalDecision:
        self.channel.last_wait_outcome = self.outcome
        return self.decision


def _request() -> ApprovalRequest:
    return ApprovalRequest(provider="claude", kind="tool", name="Bash", arguments={"command": "git status"})


def test_rejected_ticket_reason_reaches_deny_decision() -> None:
    gate = RejectionReasonGate(_Gate(WaitOutcome("rejected", "operator", "use separate commands"),
                                     ApprovalDecision.deny("denied by approver")))

    decision = asyncio.run(gate(_request()))

    assert decision.action == "deny"
    assert decision.message == "Rejected by operator: use separate commands"


def test_expired_ticket_gives_non_retry_guidance() -> None:
    gate = RejectionReasonGate(_Gate(WaitOutcome("expired"), ApprovalDecision.deny()))

    decision = asyncio.run(gate(_request()))

    assert decision.message == "Approval ticket expired without a decision; do not retry the same command"


def test_approved_ticket_still_allows() -> None:
    gate = RejectionReasonGate(_Gate(None, ApprovalDecision.allow()))

    assert asyncio.run(gate(_request())).action == "allow"


def test_card_approval_still_allows() -> None:
    gate = RejectionReasonGate(_Gate(None, ApprovalDecision.allow_for_session()))

    assert asyncio.run(gate(_request())).action == "allow_session"
