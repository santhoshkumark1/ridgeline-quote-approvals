"""Sign-off rules for stored quotes (approval_rules.md rules 1, 7 and 11).

Every non-duplicate quote has an ordered list of approval steps:
  step 1  quote specialist sign-off (always; rule 1). Any quote specialist may take it.
  step 2  the routed approver (regional manager or VP, backup already substituted), only when
          routing said an approver is required.
A step can be acted on only when every earlier step is approved, so a manager or VP can never
approve before the specialist has reviewed the flagged lines. Duplicates have no steps at all.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.reporting import Approver


class QuoteStatus(StrEnum):
    PENDING_SPECIALIST = "pending_specialist"
    PENDING_APPROVER = "pending_approver"
    APPROVED = "approved"
    REJECTED = "rejected"
    DUPLICATE = "duplicate"


class StepKind(StrEnum):
    SPECIALIST = "specialist"
    APPROVER = "approver"


class StepStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"  # a later step left undecided because the quote was rejected


class Decision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


@dataclass(frozen=True)
class Step:
    step_no: int
    kind: StepKind
    required_role: str
    assigned_approver_id: str | None  # None on the specialist step: any quote specialist
    status: StepStatus
    decided_by: str | None = None
    decided_at: str | None = None
    reason: str | None = None


class WorkflowError(Exception):
    """Base for refused actions; `http_status` is what the API returns."""

    http_status = 400


class NotFound(WorkflowError):
    http_status = 404


class Forbidden(WorkflowError):
    http_status = 403


class Conflict(WorkflowError):
    http_status = 409


def status_while_pending(step: Step) -> QuoteStatus:
    return QuoteStatus.PENDING_SPECIALIST if step.kind is StepKind.SPECIALIST else QuoteStatus.PENDING_APPROVER


def authorize(
    status: QuoteStatus,
    steps: list[Step],
    actor: Approver,
    specialist_role: str,
    duplicate_of: str | None = None,
) -> Step:
    """Returns the step `actor` may decide now, or raises Forbidden / Conflict."""
    if status is QuoteStatus.DUPLICATE:
        raise Conflict(f"quote is a duplicate of {duplicate_of} and has no approval steps")
    if status in (QuoteStatus.APPROVED, QuoteStatus.REJECTED):
        raise Conflict(f"quote is already {status}")

    pending = [s for s in steps if s.status is StepStatus.PENDING]
    if not pending:
        raise Conflict("quote has no pending approval step")
    current = min(pending, key=lambda s: s.step_no)

    # One person signs at most one step: refuses a repeat approval and self-approval of step 2.
    signed = [s for s in steps if s.decided_by == actor.approver_id]
    if signed:
        raise Conflict(f"{actor.approver_id} has already signed step {signed[0].step_no} of this quote")

    if current.kind is StepKind.SPECIALIST:
        if actor.role == specialist_role:
            return current
        if any(s.assigned_approver_id == actor.approver_id for s in pending):
            raise Conflict("the quote specialist must sign off before the approver step")
        raise Forbidden(f"only a {specialist_role} can sign off step {current.step_no}")

    if current.assigned_approver_id is None:
        raise Conflict("no approver could be assigned to this quote; it must be re-routed")
    if actor.approver_id != current.assigned_approver_id:
        raise Forbidden(f"only {current.assigned_approver_id} can approve step {current.step_no}")
    return current


def apply(decision: Decision, steps: list[Step], step: Step) -> tuple[QuoteStatus, dict[int, StepStatus]]:
    """New quote status and the step statuses that change when `step` is decided."""
    if decision is Decision.REJECT:
        changes = {step.step_no: StepStatus.REJECTED}
        changes |= {s.step_no: StepStatus.CANCELLED for s in steps
                    if s.status is StepStatus.PENDING and s.step_no != step.step_no}
        return QuoteStatus.REJECTED, changes

    changes = {step.step_no: StepStatus.APPROVED}
    remaining = sorted((s for s in steps if s.status is StepStatus.PENDING and s.step_no != step.step_no),
                       key=lambda s: s.step_no)
    return (status_while_pending(remaining[0]) if remaining else QuoteStatus.APPROVED), changes
