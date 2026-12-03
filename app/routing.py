"""Approver routing (approval_rules.md rules 6-7) and duplicate detection (rule 11)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Sequence

from app.models import Draft
from app.reporting import Approver, ReportingDatabase
from app.rules import ApprovalRules

ALL_REGIONS = "ALL"


# --- which role must approve ------------------------------------------------------------------


def required_role(net_total: Decimal, effective_discount: Decimal, rules: ApprovalRules) -> str | None:
    """Role that must approve after specialist review, or None for specialist only.

    effective_discount is the exact fraction (not the rounded display value), so a quote at
    15.004% is not mistaken for 15%.
    """
    pct = effective_discount * 100
    if pct > rules.regional_manager.max_effective_discount_pct:
        return rules.vp.role
    if (pct > rules.specialist_only.max_effective_discount_pct
            or net_total >= rules.specialist_only.net_total_below):
        return rules.regional_manager.role
    return None


# --- who holds that role, and who covers when they are out ------------------------------------


@dataclass(frozen=True)
class ApproverResult:
    approver: Approver | None
    problem: str | None = None


def is_out_of_office(approver: Approver, day: date) -> bool:
    start, end = approver.out_of_office_from, approver.out_of_office_to
    if start is None and end is None:
        return False
    return (start is None or start <= day) and (end is None or day <= end)


def find_approver(db: ReportingDatabase, role: str, region: str) -> ApproverResult:
    """The approver with this role for the region; a region-wide (ALL) holder if none is regional."""
    holders = [a for a in db.approvers.values() if a.role == role]
    matches = [a for a in holders if a.region == region] or [
        a for a in holders if a.region == ALL_REGIONS
    ]
    if not matches:
        return ApproverResult(None, f"no {role} found for region {region}")
    if len(matches) > 1:
        ids = ", ".join(sorted(a.approver_id for a in matches))
        return ApproverResult(None, f"several {role} approvers match region {region}: {ids}")
    return ApproverResult(matches[0])


def resolve_available(db: ReportingDatabase, approver: Approver, day: date) -> ApproverResult:
    """Follows backup_approver_id while the current approver is out of office (rule 7)."""
    current, seen = approver, [approver.approver_id]
    while is_out_of_office(current, day):
        backup_id = current.backup_approver_id
        if backup_id is None:
            return ApproverResult(None, f"{' -> '.join(seen)} out of office on {day} and no backup")
        if backup_id in seen:
            return ApproverResult(None, f"backup chain loops: {' -> '.join(seen + [backup_id])}")
        if backup_id not in db.approvers:
            return ApproverResult(None, f"backup approver {backup_id} for {current.approver_id} not found")
        current = db.approvers[backup_id]
        seen.append(backup_id)
    return ApproverResult(current)


# --- duplicates -------------------------------------------------------------------------------


def line_signature(draft: Draft) -> Counter:
    """Lines compared as (part, quantity, unit), ignoring order, descriptions and confidence."""
    return Counter(
        (line.part_number.strip().upper(), line.quantity, line.unit.strip().upper())
        for line in draft.lines
    )


def find_duplicates(drafts: Sequence[Draft], window: timedelta) -> dict[str, str]:
    """Maps a duplicate draft_id to the draft_id of the original it repeats.

    A draft is a duplicate if an earlier draft with the same rfq_id and the same lines was
    received in the preceding `window`. If that earlier draft was itself a duplicate, the result
    points at its original, so every duplicate names the draft that holds the approval request.
    """
    duplicate_of: dict[str, str] = {}
    seen: list[Draft] = []
    for draft in drafts:
        signature = line_signature(draft)
        for earlier in reversed(seen):  # most recent first
            gap = draft.created_at - earlier.created_at
            if (earlier.rfq_id == draft.rfq_id and timedelta(0) <= gap <= window
                    and line_signature(earlier) == signature):
                duplicate_of[draft.draft_id] = duplicate_of.get(earlier.draft_id, earlier.draft_id)
                break
        seen.append(draft)
    return duplicate_of
