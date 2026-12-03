from decimal import Decimal as D

import pytest

from app.config import PROJECT_ROOT
from app.drafts import load_drafts
from app.models import FlagCode
from app.pricing import price_draft
from app.reporting import load_reporting_database
from tests.conftest import make_draft, make_settings


def codes(flags):
    return [f.code for f in flags]


def price(export_dir, lines, contracts=None, discount=0, customer_id="C1", **kw):
    db = load_reporting_database(export_dir(contracts=contracts, **kw.pop("export", {})))
    return price_draft(make_draft(lines, customer_id=customer_id, discount=discount), db,
                       make_settings(**kw))


# --- rule 3: contract vs list ----------------------------------------------------------------


def test_valid_contract_price_is_used(export_dir):
    q = price(export_dir, [("P1", 3)], contracts="C1,P1,8.50,2026-01-01,2026-12-31\n")
    line = q.lines[0]
    assert (line.price_source, line.unit_price, line.line_amount) == ("contract", D("8.50"), D("25.50"))
    assert line.list_amount == D("30.00")
    assert q.all_flags == []


@pytest.mark.parametrize("valid_from, valid_to", [
    ("2026-10-12", "2026-12-31"),  # starts today
    ("2026-01-01", "2026-10-12"),  # ends today (inclusive)
])
def test_contract_validity_boundaries_are_inclusive(export_dir, valid_from, valid_to):
    q = price(export_dir, [("P1", 1)], contracts=f"C1,P1,8.50,{valid_from},{valid_to}\n")
    assert q.lines[0].price_source == "contract"


def test_no_contract_uses_list_price_without_flag(export_dir):
    q = price(export_dir, [("P1", 2)])
    assert (q.lines[0].price_source, q.lines[0].unit_price) == ("list", D("10.00"))
    assert q.all_flags == []


def test_future_contract_uses_list_price_without_flag(export_dir):
    q = price(export_dir, [("P1", 1)], contracts="C1,P1,8.50,2026-11-01,2026-12-31\n")
    assert q.lines[0].price_source == "list"
    assert q.all_flags == []


# --- rule 4: expired contract ----------------------------------------------------------------


def test_expired_contract_uses_list_price_and_flags_line(export_dir):
    q = price(export_dir, [("P1", 1)], contracts="C1,P1,8.50,2026-01-01,2026-10-11\n")
    line = q.lines[0]
    assert (line.price_source, line.unit_price) == ("list", D("10.00"))
    assert codes(line.flags) == [FlagCode.CONTRACT_EXPIRED]
    assert "2026-10-11" in line.flags[0].message
    assert q.net_total == D("10.00")  # flagged, but still priced


def test_current_contract_wins_over_an_expired_one(export_dir):
    q = price(export_dir, [("P1", 1)], contracts=(
        "C1,P1,7.00,2025-01-01,2025-12-31\n"
        "C1,P1,8.50,2026-01-01,2026-12-31\n"
    ))
    assert q.lines[0].unit_price == D("8.50")
    assert q.all_flags == []


def test_conflicting_valid_contracts_leave_price_empty(export_dir):
    q = price(export_dir, [("P1", 1)], contracts=(
        "C1,P1,8.50,2026-01-01,2026-12-31\n"
        "C1,P1,9.00,2026-06-01,2026-12-31\n"
    ))
    assert q.lines[0].unit_price is None
    assert FlagCode.CONTRACT_CONFLICT in codes(q.lines[0].flags)
    assert q.net_total is None and q.list_total is None


# --- rules 5 and 6: discount, totals, rounding -----------------------------------------------


def test_discount_applies_on_top_and_effective_discount_is_against_list(export_dir):
    # P1: contract 8.00 x 10 = 80.00; P2: list 4.99 x 3 = 14.97. 10% off both.
    q = price(export_dir, [("P1", 10), ("P2", 3)], discount=10,
              contracts="C1,P1,8.00,2026-01-01,2026-12-31\n")
    assert [l.net_amount for l in q.lines] == [D("72.00"), D("13.47")]  # 13.473 -> 13.47
    assert q.list_total == D("114.97")
    assert q.net_total == D("85.47")
    assert q.effective_discount == 1 - D("85.47") / D("114.97")
    assert q.effective_discount_pct == D("25.66")


def test_line_net_rounds_half_up_to_cents(export_dir):
    q = price(export_dir, [("P2", 1)], discount=50)  # 4.99 / 2 = 2.495
    assert q.lines[0].net_amount == D("2.50")


def test_amounts_are_decimal_with_two_places(export_dir):
    q = price(export_dir, [("P2", 7)], discount=D("12.5"))
    for value in (q.lines[0].line_amount, q.lines[0].net_amount, q.list_total, q.net_total):
        assert isinstance(value, D) and value.as_tuple().exponent == -2


# --- missing prices --------------------------------------------------------------------------


@pytest.mark.parametrize("part, code", [
    ("P404", FlagCode.PART_NOT_FOUND),
    ("P3", FlagCode.LIST_PRICE_MISSING),
])
def test_missing_price_is_flagged_and_totals_left_empty(export_dir, part, code):
    q = price(export_dir, [("P1", 1), (part, 1)])
    assert code in codes(q.lines[1].flags)
    assert FlagCode.PRICE_MISSING in codes(q.flags)
    assert (q.list_total, q.net_total, q.effective_discount, q.effective_discount_pct) == (None,) * 4
    assert q.lines[0].net_amount == D("10.00")  # the priced line is still shown


def test_unknown_customer_leaves_prices_empty(export_dir):
    q = price(export_dir, [("P1", 1)], customer_id="C999")
    assert codes(q.flags) == [FlagCode.CUSTOMER_NOT_FOUND, FlagCode.PRICE_MISSING]
    assert q.lines[0].unit_price is None and q.net_total is None


# --- rule 10: export age ---------------------------------------------------------------------


@pytest.mark.parametrize("reference, stale", [
    ("2026-10-12T14:00:00-05:00", False),  # exactly 36 h
    ("2026-10-12T14:00:01-05:00", True),
    ("2026-10-12T09:30:00-05:00", False),  # 31.5 h
])
def test_export_older_than_limit_flags_quote(export_dir, reference, stale):
    q = price(export_dir, [("P1", 1)], reference=reference)
    assert (FlagCode.EXPORT_STALE in codes(q.flags)) is stale


def test_export_after_reference_time_is_flagged(export_dir):
    q = price(export_dir, [("P1", 1)], reference="2026-10-10T09:30:00-05:00")
    assert FlagCode.EXPORT_AFTER_REFERENCE_TIME in codes(q.flags)


# --- sample data -----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sample():
    settings = make_settings()
    db = load_reporting_database(settings.reporting_dir)
    drafts = load_drafts(PROJECT_ROOT / "data" / "draft_quotes.json")
    return {d.draft_id: price_draft(d, db, settings) for d in drafts}


def test_sample_contract_prices_push_dq_24103_over_25_percent(sample):
    assert sample["DQ-24103"].effective_discount_pct == D("26.22")


def test_sample_dq_24107_flags_expired_contract(sample):
    line = sample["DQ-24107"].lines[0]
    assert (line.part_number, line.price_source, line.unit_price) == ("RL171482", "list", D("8.40"))
    assert codes(line.flags) == [FlagCode.CONTRACT_EXPIRED]


def test_sample_export_is_fresh_at_default_reference_time(sample):
    assert all(q.export_age_hours == D("31.5") for q in sample.values())
    assert not any(FlagCode.EXPORT_STALE in codes(q.flags) for q in sample.values())
