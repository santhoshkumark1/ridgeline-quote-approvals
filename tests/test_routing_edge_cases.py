"""Cases that must never fall through to specialist_only or pick an arbitrary approver."""

import shutil
from datetime import datetime

import pytest

from app.config import PROJECT_ROOT
from app.drafts import load_drafts
from app.processing import Status, route_draft
from app.reporting import load_reporting_database
from app.stock import StockLookup
from tests.conftest import make_draft, make_settings

HEADER = "approver_id,name,role,region,backup_approver_id,out_of_office_from,out_of_office_to\n"
DRAFTS = {d.draft_id: d for d in load_drafts(PROJECT_ROOT / "data" / "draft_quotes.json")}


@pytest.fixture
def real_export(tmp_path):
    """A copy of the real export whose approvers.csv a test can replace."""
    folder = tmp_path / "reporting_db"
    shutil.copytree(PROJECT_ROOT / "data" / "reporting_db", folder)

    def with_approvers(rows: str):
        (folder / "approvers.csv").write_text(HEADER + rows)
        return load_reporting_database(folder)

    return folder, with_approvers


def route(db, draft_id_or_draft):
    draft = DRAFTS.get(draft_id_or_draft, draft_id_or_draft)
    return route_draft(draft, db, make_settings(), StockLookup())


def flag(result, code):
    """The reason text of the quote-level flag with this code."""
    matches = [f.reason for f in result.specialist_review_flags
               if f.line is None and f.reason.startswith(code + ":")]
    assert len(matches) == 1, result.specialist_review_flags
    return matches[0]


def quote_reasons(result):
    return [f.reason.split(":")[0] for f in result.specialist_review_flags if f.line is None]


# DQ-24102: West customer, 18% -> needs the West regional manager.
# DQ-24106: Central customer, net >= $25k -> needs the Central regional manager.
# DQ-24103: 26.22% -> needs the VP.

def test_region_with_no_regional_manager_is_flagged_not_specialist_only(real_export):
    _, with_approvers = real_export
    db = with_approvers(
        "U02,Tom,regional_manager,Central,U04,,\n"
        "U04,Grant,sales_operations_director,ALL,U05,,\n"
        "U05,Dana,vp_sales,ALL,,,\n"
    )
    r = route(db, "DQ-24102")
    assert (r.status, r.approver_id) == (Status.APPROVER_REQUIRED, None)
    assert "no_approver" in quote_reasons(r)
    assert "no regional_manager found for region West" in flag(r, "no_approver")


def test_two_regional_managers_for_a_region_is_flagged_not_picked(real_export):
    _, with_approvers = real_export
    db = with_approvers(
        "U01,Priya,regional_manager,West,U04,,\n"
        "U06,Second,regional_manager,West,U04,,\n"
        "U04,Grant,sales_operations_director,ALL,U05,,\n"
        "U05,Dana,vp_sales,ALL,,,\n"
    )
    r = route(db, "DQ-24102")
    assert (r.status, r.approver_id) == (Status.APPROVER_REQUIRED, None)
    assert "several regional_manager approvers match region West: U01, U06" in flag(r, "no_approver")

def test_backup_also_out_moves_down_the_chain(real_export):
    _, with_approvers = real_export
    db = with_approvers(
        "U02,Tom,regional_manager,Central,U04,2026-10-12,2026-10-16\n"
        "U04,Grant,sales_operations_director,ALL,U05,2026-10-12,2026-10-12\n"
        "U05,Dana,vp_sales,ALL,,,\n"
    )
    r = route(db, "DQ-24106")
    assert (r.status, r.approver_id) == (Status.APPROVER_REQUIRED, "U05")


def test_whole_backup_chain_out_is_flagged_with_no_approver(real_export):
    _, with_approvers = real_export
    db = with_approvers(
        "U02,Tom,regional_manager,Central,U04,2026-10-12,2026-10-16\n"
        "U04,Grant,sales_operations_director,ALL,U05,2026-10-12,2026-10-12\n"
        "U05,Dana,vp_sales,ALL,,2026-10-01,2026-10-31\n"
    )
    r = route(db, "DQ-24106")
    assert (r.status, r.approver_id) == (Status.APPROVER_REQUIRED, None)
    assert "U02 -> U04 -> U05 out of office on 2026-10-12 and no backup" in flag(r, "no_available_approver")

def test_vp_out_with_no_backup_is_flagged(real_export):
    _, with_approvers = real_export
    db = with_approvers("U05,Dana,vp_sales,ALL,,2026-10-12,2026-10-12\n")
    r = route(db, "DQ-24103")
    assert (r.status, r.approver_id) == (Status.APPROVER_REQUIRED, None)
    assert "no_available_approver" in quote_reasons(r)


def test_backup_that_does_not_exist_is_flagged(real_export):
    _, with_approvers = real_export
    db = with_approvers("U02,Tom,regional_manager,Central,U99,2026-10-12,2026-10-16\n")
    r = route(db, "DQ-24106")
    assert r.approver_id is None
    assert "backup approver U99 for U02 not found" in flag(r, "no_available_approver")

@pytest.mark.parametrize("lines, customer", [
    ([("RL104165", 1), ("RL999999", 1)], "C1002"),   # part not in catalog
    ([("RL104165", 1)], "C9999"),                    # customer unknown: contract cannot be checked
])
def test_incomplete_pricing_is_never_specialist_only(real_export, lines, customer):
    folder, _ = real_export
    db = load_reporting_database(folder)
    # A tiny, low-discount quote that would be specialist_only if it were priced.
    r = route(db, make_draft(lines, customer_id=customer, discount=0))
    assert (r.status, r.approver_id) == (Status.APPROVER_REQUIRED, None)
    assert (r.net_total, r.effective_discount_pct) == (None, None)
    assert "cannot_route" in quote_reasons(r)


def test_missing_list_price_is_never_specialist_only(real_export):
    folder, _ = real_export
    products = folder / "products.csv"
    products.write_text(products.read_text().replace(
        "RL104165,\"Deep groove ball bearing 6205-2RS, rubber sealed both sides\",Bearings,EA,9.30,",
        "RL104165,\"Deep groove ball bearing 6205-2RS, rubber sealed both sides\",Bearings,EA,,",
    ))
    r = route(load_reporting_database(folder), "DQ-24101")
    assert (r.status, r.net_total) == (Status.APPROVER_REQUIRED, None)
    assert "list_price_missing" in [f.reason.split(":")[0] for f in r.specialist_review_flags]
