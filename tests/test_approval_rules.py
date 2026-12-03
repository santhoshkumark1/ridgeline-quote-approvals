"""Approval policy scenarios, end to end: draft -> pricing -> routing (approval_rules.md).

Each test prices a small draft against a purpose-built export whose list prices make the
effective discount and net total land exactly on the boundary being tested.
"""

from datetime import datetime, timedelta
from decimal import Decimal as D

import httpx
import pytest

from app.config import StockApiSettings
from app.processing import Status, process_drafts
from app.reporting import load_reporting_database
from app.stock import StockClient, StockLookup, StockReading
from tests.conftest import make_draft, make_settings

FRESH = datetime.fromisoformat("2026-10-12T08:00:00-05:00")  # 1.5 h before the reference time


@pytest.fixture
def db(tmp_path):
    (tmp_path / "products.csv").write_text(
        "part_number,description,category,unit,list_price,status,replaced_by,primary_warehouse\n"
        "P100,Hundred,Misc,EA,100.00,active,,DAL\n"
        "P1000,Thousand,Misc,EA,1000.00,active,,DAL\n"
        "PBIG,Just under 25k,Misc,EA,24999.99,active,,DAL\n"
    )
    (tmp_path / "customers.csv").write_text(
        "customer_id,name,region,pricing_tier\n"
        "CW,West customer,West,standard\n"
        "CC,Central customer,Central,standard\n"
    )
    (tmp_path / "contract_prices.csv").write_text(
        "customer_id,part_number,contract_price,valid_from,valid_to\n"
    )
    (tmp_path / "approvers.csv").write_text(
        "approver_id,name,role,region,backup_approver_id,out_of_office_from,out_of_office_to\n"
        "RM_W,West manager,regional_manager,West,DIR,,\n"
        "RM_C,Central manager,regional_manager,Central,DIR,2026-10-12,2026-10-16\n"
        "DIR,Sales ops director,sales_operations_director,ALL,VP,,\n"
        "VP,VP of Sales,vp_sales,ALL,,,\n"
        "S1,Specialist,quote_specialist,ALL,,,\n"
    )
    (tmp_path / "export_metadata.json").write_text(
        '{"source": "test", "exported_at": "2026-10-11T02:00:00-05:00", "tables": [], "note": ""}'
    )
    return load_reporting_database(tmp_path)


def in_stock(*parts) -> StockLookup:
    lookup = StockLookup()
    for part in parts:
        lookup.readings[part] = StockReading(part, {"DAL": 100, "PHX": 100, "ATL": 100}, FRESH)
    return lookup


def route(db, lines, discount, customer="CW", stock=None):
    draft = make_draft(lines, customer_id=customer, discount=discount)
    stock = stock or in_stock(*(part for part, _ in lines))
    return process_drafts([draft], db, make_settings(), stock)[0]


def check(result, status, approver, net, pct):
    assert (result.status, result.approver_id) == (status, approver)
    assert (result.net_total, result.effective_discount_pct) == (D(net), D(pct))
    assert result.specialist_review_flags == []  # a clean quote: only the tier decides routing


# --- tier 1: quote specialist only (<= 15% and net under $25,000) -----------------------------


def test_small_quote_with_modest_discount_is_specialist_only(db):
    check(route(db, [("P100", 10)], 8), Status.SPECIALIST_ONLY, None, "920.00", "8.00")


def test_exactly_15_percent_is_still_specialist_only(db):
    check(route(db, [("P100", 1)], 15), Status.SPECIALIST_ONLY, None, "85.00", "15.00")


def test_just_under_25k_is_still_specialist_only(db):
    check(route(db, [("PBIG", 1)], 0), Status.SPECIALIST_ONLY, None, "24999.99", "0.00")


# --- tier 2: regional manager (over 15% up to 25%, or net $25,000 or more) --------------------


def test_just_over_15_percent_goes_to_regional_manager(db):
    check(route(db, [("P100", 1)], D("15.01")), Status.APPROVER_REQUIRED, "RM_W", "84.99", "15.01")


def test_exactly_25_percent_still_goes_to_regional_manager(db):
    check(route(db, [("P100", 1)], 25), Status.APPROVER_REQUIRED, "RM_W", "75.00", "25.00")


def test_exactly_25k_net_goes_to_regional_manager_even_with_no_discount(db):
    check(route(db, [("P1000", 25)], 0), Status.APPROVER_REQUIRED, "RM_W", "25000.00", "0.00")


# --- tier 3: VP of Sales (over 25%) -----------------------------------------------------------


def test_just_over_25_percent_goes_to_vp(db):
    check(route(db, [("P100", 1)], D("25.01")), Status.APPROVER_REQUIRED, "VP", "74.99", "25.01")


def test_vp_rule_beats_manager_rule_when_both_apply(db):
    # Net $35,000 alone would need the regional manager; 30% off needs the VP. VP wins.
    check(route(db, [("P1000", 50)], 30), Status.APPROVER_REQUIRED, "VP", "35000.00", "30.00")


# --- rule 7: backup when the manager is out of office -----------------------------------------


def test_manager_out_of_office_routes_to_their_backup(db):
    # Central manager RM_C is out Oct 12-16; their backup_approver_id is DIR.
    check(route(db, [("P100", 1)], 20, customer="CC"), Status.APPROVER_REQUIRED, "DIR", "80.00", "20.00")
    result = route(db, [("P100", 1)], 20, customer="CC")
    assert result.primary_approver_id == "RM_C"  # who it was meant for, kept for the audit trail


# --- rule 11: duplicates ----------------------------------------------------------------------


def test_resubmitted_draft_is_a_duplicate_with_no_approval_request(db):
    original = make_draft([("P100", 3)], customer_id="CW", discount=18, draft_id="D1", rfq_id="RFQ-9")
    resubmitted = make_draft([("P100", 3)], customer_id="CW", discount=18, draft_id="D2", rfq_id="RFQ-9") \
        .model_copy(update={"created_at": original.created_at + timedelta(hours=1)})

    first, second = process_drafts([original, resubmitted], db, make_settings(), in_stock("P100"))

    assert (first.status, first.approver_id, first.duplicate_of) == (Status.APPROVER_REQUIRED, "RM_W", None)
    assert (second.status, second.approver_id, second.duplicate_of) == (Status.DUPLICATE, None, "D1")
    assert second.specialist_review_flags == []


# --- stock API keeps failing ------------------------------------------------------------------


def test_stock_api_down_marks_quote_stock_unavailable_without_blocking(db):
    calls, waits = [], []

    def always_503(request):
        calls.append(request)
        return httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": 2})

    settings = StockApiSettings(base_url="http://stock.test", max_retries=3,
                                backoff_base_seconds=0.5, backoff_max_seconds=8)
    with StockClient(settings, transport=httpx.MockTransport(always_503), sleep=waits.append) as client:
        lookup = client.get_stock(["P100"])

    assert len(calls) == 4                 # first try + 3 retries, then it gives up
    assert waits == [2, 2, 2]              # retry_after (2 s) wins over the 0.5 s and 1 s backoff, equals the 2 s one
    assert lookup.readings == {}           # no inventory figure is invented

    result = route(db, [("P100", 1)], 20, stock=lookup)
    assert (result.status, result.approver_id) == (Status.APPROVER_REQUIRED, "RM_W")  # still routed
    [flag] = result.specialist_review_flags
    assert flag.line is None
    assert flag.reason.startswith("stock_unavailable: could not read stock for P100")
    assert "gave up after 4 attempt(s)" in flag.reason
