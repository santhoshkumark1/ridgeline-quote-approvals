"""Quote pricing, following data/approval_rules.md rules 3-6 and the export-age part of rule 10.

- Rule 3: contract price when one is valid on the business date (valid_from <= today <= valid_to),
  otherwise list price.
- Rule 4: contract exists but has expired -> list price, line flagged.
- Rule 5: proposed_discount_pct applied on top of whichever price was used.
- Rule 6: effective discount = 1 - net total / total at list price.
- Rule 10: export older than the configured limit -> quote flagged.

Money is Decimal throughout. Each line's net is rounded half-up to cents, and the quote totals
are the sums of the rounded lines, so the lines always add up to the total shown.
A price that cannot be determined is flagged and the quote totals are left empty (None):
this module never guesses a price.
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.config import Settings
from app.models import Draft, DraftLine, Flag, FlagCode, PricedLine, PricedQuote
from app.reporting import ContractPrice, ReportingDatabase

CENT = Decimal("0.01")
HUNDRED = Decimal(100)


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _resolve_contract(
    contracts: tuple[ContractPrice, ...], today: date
) -> tuple[Decimal | None, bool, list[Flag]]:
    """Returns (contract price or None, whether a valid contract governs the line, flags)."""
    valid = [c for c in contracts if c.is_valid_on(today)]
    if valid:
        prices = {c.contract_price for c in valid}
        if None in prices:
            return None, True, [Flag(
                code=FlagCode.CONTRACT_PRICE_MISSING,
                message="A contract valid today has no price in the export.",
            )]
        if len(prices) > 1:
            listed = ", ".join(str(p) for p in sorted(prices))
            return None, True, [Flag(
                code=FlagCode.CONTRACT_CONFLICT,
                message=f"Several contracts are valid today with different prices: {listed}.",
            )]
        return prices.pop(), True, []

    expired = [c for c in contracts if c.is_expired_on(today)]
    if expired:
        latest = max(expired, key=lambda c: c.valid_to)
        return None, False, [Flag(
            code=FlagCode.CONTRACT_EXPIRED,
            message=(
                f"Contract price {latest.contract_price} expired on {latest.valid_to.isoformat()}; "
                "list price used."
            ),
        )]
    # No contract, or only future-dated ones: list price applies, nothing to flag.
    return None, False, []


def _price_line(
    draft_line: DraftLine,
    draft: Draft,
    db: ReportingDatabase,
    today: date,
    customer_known: bool,
    discount_factor: Decimal,
) -> PricedLine:
    flags: list[Flag] = []
    product = db.products.get(draft_line.part_number)

    list_unit: Decimal | None = None
    if product is None:
        flags.append(Flag(
            code=FlagCode.PART_NOT_FOUND,
            message=f"Part {draft_line.part_number} is not in the reporting database.",
        ))
    elif product.list_price is None:
        flags.append(Flag(
            code=FlagCode.LIST_PRICE_MISSING,
            message=f"Part {draft_line.part_number} has no list price in the export.",
        ))
    else:
        list_unit = product.list_price

    unit_price: Decimal | None = None
    source = None
    if customer_known:
        contract_price, contract_governs, contract_flags = _resolve_contract(
            db.contracts_for(draft.customer_id, draft_line.part_number), today
        )
        flags.extend(contract_flags)
        if contract_governs:
            if contract_price is not None:
                unit_price, source = contract_price, "contract"
        elif list_unit is not None:
            unit_price, source = list_unit, "list"
    # Unknown customer: we cannot tell whether a contract applies, so no unit price.

    quantity = Decimal(draft_line.quantity)
    list_amount = money(list_unit * quantity) if list_unit is not None else None
    line_amount = money(unit_price * quantity) if unit_price is not None else None
    net_amount = money(line_amount * discount_factor) if line_amount is not None else None

    return PricedLine(
        line=draft_line.line,
        part_number=draft_line.part_number,
        quantity=draft_line.quantity,
        list_unit_price=list_unit,
        price_source=source,
        unit_price=unit_price,
        list_amount=list_amount,
        line_amount=line_amount,
        net_amount=net_amount,
        flags=flags,
    )


def price_draft(draft: Draft, db: ReportingDatabase, settings: Settings) -> PricedQuote:
    today = settings.business_date
    quote_flags: list[Flag] = []

    # Rule 10 (export part): checked per quote against the reference time.
    age = settings.reference_time - db.metadata.exported_at
    age_hours = Decimal(age.total_seconds()) / Decimal(3600)
    if age.total_seconds() < 0:
        quote_flags.append(Flag(
            code=FlagCode.EXPORT_AFTER_REFERENCE_TIME,
            message="The reporting export is dated after the reference time.",
        ))
    elif age > settings.export_max_age:
        limit = Decimal(settings.export_max_age.total_seconds()) / Decimal(3600)
        quote_flags.append(Flag(
            code=FlagCode.EXPORT_STALE,
            message=(
                f"Reporting export is {age_hours.quantize(Decimal('0.1'))} h old "
                f"(limit {limit.normalize()} h); prices must be confirmed."
            ),
        ))

    customer_known = draft.customer_id in db.customers
    if not customer_known:
        quote_flags.append(Flag(
            code=FlagCode.CUSTOMER_NOT_FOUND,
            message=f"Customer {draft.customer_id} is not in the reporting database.",
        ))

    discount_factor = 1 - draft.proposed_discount_pct / HUNDRED
    lines = [
        _price_line(line, draft, db, today, customer_known, discount_factor)
        for line in draft.lines
    ]

    list_total = net_total = effective = effective_pct = None
    missing = [l.line for l in lines if l.list_amount is None or l.net_amount is None]
    if missing:
        quote_flags.append(Flag(
            code=FlagCode.PRICE_MISSING,
            message=f"Price missing on line(s) {', '.join(map(str, missing))}; totals not calculated.",
        ))
    else:
        list_total = sum((l.list_amount for l in lines), Decimal("0.00"))
        net_total = sum((l.net_amount for l in lines), Decimal("0.00"))
        if list_total > 0:
            effective = 1 - net_total / list_total
            effective_pct = money(effective * HUNDRED)

    return PricedQuote(
        draft_id=draft.draft_id,
        rfq_id=draft.rfq_id,
        customer_id=draft.customer_id,
        reference_time=settings.reference_time,
        proposed_discount_pct=draft.proposed_discount_pct,
        lines=lines,
        list_total=list_total,
        net_total=net_total,
        effective_discount=effective,
        effective_discount_pct=effective_pct,
        export_exported_at=db.metadata.exported_at,
        export_age_hours=age_hours.quantize(Decimal("0.1")),
        flags=quote_flags,
    )
