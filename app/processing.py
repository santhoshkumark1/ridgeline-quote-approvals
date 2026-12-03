"""Turns drafts into routing results: pricing, specialist review flags, approver, duplicates."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Sequence

from pydantic import BaseModel, ConfigDict, PrivateAttr

from app.config import Settings
from app.models import Draft, PricedQuote
from app.pricing import price_draft
from app.reporting import ReportingDatabase
from app.routing import find_approver, find_duplicates, required_role, resolve_available
from app.stock import StockLookup


class Status(StrEnum):
    SPECIALIST_ONLY = "specialist_only"
    APPROVER_REQUIRED = "approver_required"
    DUPLICATE = "duplicate"


class ReviewFlag(BaseModel):
    model_config = ConfigDict(frozen=True)

    line: int | None  # None for quote-level flags
    reason: str


class RoutingResult(BaseModel):
    """One entry of outputs/routing_results.json: exactly these seven fields, in this order."""

    draft_id: str
    status: Status
    net_total: Decimal | None
    effective_discount_pct: Decimal | None
    approver_id: str | None  # None for specialist_only and duplicate; backup already applied
    specialist_review_flags: list[ReviewFlag]
    duplicate_of: str | None

    # Routing detail for the service layer. Private attributes are never serialised, so the
    # JSON output keeps exactly the seven fields above.
    _required_role: str | None = PrivateAttr(default=None)       # e.g. regional_manager
    _primary_approver_id: str | None = PrivateAttr(default=None)  # before backup substitution

    @property
    def required_role(self) -> str | None:
        return self._required_role

    @property
    def primary_approver_id(self) -> str | None:
        return self._primary_approver_id


def _hours(delta: timedelta) -> Decimal:
    return (Decimal(delta.total_seconds()) / 3600).quantize(Decimal("0.1"))


def _pricing_flags(priced: PricedQuote) -> list[ReviewFlag]:
    flags = [ReviewFlag(line=None, reason=f"{f.code}: {f.message}") for f in priced.flags]
    for line in priced.lines:
        flags += [ReviewFlag(line=line.line, reason=f"{f.code}: {f.message}") for f in line.flags]
    return flags


def _line_review_flags(draft: Draft, stock: StockLookup, settings: Settings) -> list[ReviewFlag]:
    rules = settings.rules.line_review
    max_age = timedelta(hours=float(rules.max_stock_age_hours))
    flags: list[ReviewFlag] = []
    unavailable: list[str] = []

    for line in draft.lines:
        # Rule 8: extraction confidence.
        if Decimal(str(line.extraction_confidence)) < rules.min_extraction_confidence:
            flags.append(ReviewFlag(line=line.line, reason=(
                f"low_extraction_confidence: {line.extraction_confidence} is below "
                f"{rules.min_extraction_confidence}"
            )))

        # Rules 9 and 10: stock.
        part = line.part_number
        if part in stock.not_found:
            flags.append(ReviewFlag(line=line.line, reason=(
                f"stock_part_not_found: {part} is not in the stock API; "
                "specialist decides backorder, substitute or remove"
            )))
        elif part in stock.readings:
            reading = stock.readings[part]
            if reading.total == 0:
                levels = ", ".join(f"{w} {n}" for w, n in reading.warehouses.items()) or "no warehouses"
                flags.append(ReviewFlag(line=line.line, reason=(
                    f"out_of_stock: {part} has no stock in any warehouse ({levels}); "
                    "specialist decides backorder, substitute or remove"
                )))
            age = settings.reference_time - reading.as_of
            if age > max_age:
                flags.append(ReviewFlag(line=line.line, reason=(
                    f"stale_stock_reading: {part} reading from {reading.as_of.isoformat()} is "
                    f"{_hours(age)} h old (limit {rules.max_stock_age_hours} h); stock must be confirmed"
                )))
            elif age < timedelta(0):
                flags.append(ReviewFlag(line=line.line, reason=(
                    f"stock_reading_after_reference_time: {part} reading is dated "
                    f"{reading.as_of.isoformat()}"
                )))
        elif part not in unavailable:
            unavailable.append(part)

    if unavailable:
        reasons = sorted({stock.unavailable.get(p, "not requested") for p in unavailable})
        flags.append(ReviewFlag(line=None, reason=(
            f"stock_unavailable: could not read stock for {', '.join(unavailable)} "
            f"({'; '.join(reasons)}); inventory not checked"
        )))
    return flags


def route_draft(
    draft: Draft, db: ReportingDatabase, settings: Settings, stock: StockLookup
) -> RoutingResult:
    priced = price_draft(draft, db, settings)
    flags = _pricing_flags(priced) + _line_review_flags(draft, stock, settings)

    role: str | None = None
    primary: str | None = None

    def result(status: Status, approver_id: str | None) -> RoutingResult:
        routed = RoutingResult(
            draft_id=draft.draft_id,
            status=status,
            net_total=priced.net_total,
            effective_discount_pct=priced.effective_discount_pct,
            approver_id=approver_id,
            # quote-level flags first, then by line; stable within each group
            specialist_review_flags=sorted(flags, key=lambda f: (f.line is not None, f.line or 0)),
            duplicate_of=None,
        )
        routed._required_role, routed._primary_approver_id = role, primary
        return routed

    # Never default to specialist_only: without both totals the tier is unknown.
    if priced.net_total is None or priced.effective_discount is None:
        why = ("totals are missing" if priced.net_total is None
               else "the total at list price is zero, so the effective discount is undefined")
        flags.append(ReviewFlag(line=None, reason=(
            f"cannot_route: {why}; the required approver cannot be determined"
        )))
        return result(Status.APPROVER_REQUIRED, None)

    role = required_role(priced.net_total, priced.effective_discount, settings.rules)
    if role is None:
        return result(Status.SPECIALIST_ONLY, None)

    customer = db.customers.get(draft.customer_id)
    found = find_approver(db, role, customer.region) if customer else None
    if found is None or found.approver is None:
        problem = found.problem if found else f"customer {draft.customer_id} is not in the reporting database"
        flags.append(ReviewFlag(line=None, reason=f"no_approver: {problem}"))
        return result(Status.APPROVER_REQUIRED, None)

    primary = found.approver.approver_id
    available = resolve_available(db, found.approver, settings.business_date)
    if available.approver is None:
        flags.append(ReviewFlag(line=None, reason=f"no_available_approver: {available.problem}"))
    return result(
        Status.APPROVER_REQUIRED,
        available.approver.approver_id if available.approver else None,
    )


def process_drafts(
    drafts: Sequence[Draft],
    db: ReportingDatabase,
    settings: Settings,
    stock: StockLookup,
    prior: Sequence[Draft] = (),
) -> list[RoutingResult]:
    """Routes drafts in the order given. Duplicates get no approval request (rule 11).

    `prior` are drafts received earlier (e.g. already stored); they count as originals for
    duplicate detection but get no result of their own.
    """
    window = timedelta(hours=float(settings.rules.duplicates.window_hours))
    duplicate_of = find_duplicates([*prior, *drafts], window)
    results = []
    for draft in drafts:
        if draft.draft_id in duplicate_of:
            priced = price_draft(draft, db, settings)
            results.append(RoutingResult(
                draft_id=draft.draft_id,
                status=Status.DUPLICATE,
                net_total=priced.net_total,
                effective_discount_pct=priced.effective_discount_pct,
                approver_id=None,
                specialist_review_flags=[],
                duplicate_of=duplicate_of[draft.draft_id],
            ))
        else:
            results.append(route_draft(draft, db, settings, stock))
    return results
