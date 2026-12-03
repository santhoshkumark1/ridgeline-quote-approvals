from datetime import date, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.reporting import load_reporting_database
from app.routing import find_approver, find_duplicates, required_role, resolve_available
from tests.conftest import RULES, make_draft

DAY = date(2026, 10, 12)


@pytest.mark.parametrize("net, pct, role", [
    ("1000.00", "15", None),                      # 15% or less and under $25k
    ("24999.99", "0", None),
    ("25000.00", "0", "regional_manager"),        # $25,000 or more
    ("1000.00", "15.0001", "regional_manager"),   # just over 15%
    ("1000.00", "25", "regional_manager"),        # up to 25%
    ("1000.00", "25.0001", "vp_sales"),           # over 25%
    ("99999.00", "30", "vp_sales"),
])
def test_required_role_thresholds(net, pct, role):
    assert required_role(D(net), D(pct) / 100, RULES) == role


@pytest.fixture
def db(export_dir, tmp_path):
    folder = export_dir()
    (folder / "approvers.csv").write_text(
        "approver_id,name,role,region,backup_approver_id,out_of_office_from,out_of_office_to\n"
        "R1,West RM,regional_manager,West,DIR,,\n"
        "R2,Central RM,regional_manager,Central,DIR,2026-10-12,2026-10-16\n"
        "DIR,Director,sales_operations_director,ALL,VP,,\n"
        "VP,VP,vp_sales,ALL,,,\n"
        "A,Loop A,loop_role,North,B,2026-10-01,2026-10-31\n"
        "B,Loop B,other,North,A,2026-10-01,2026-10-31\n"
    )
    return load_reporting_database(folder)


def test_finds_approver_by_role_and_region(db):
    assert find_approver(db, "regional_manager", "West").approver.approver_id == "R1"
    assert find_approver(db, "vp_sales", "East").approver.approver_id == "VP"  # region ALL
    assert find_approver(db, "regional_manager", "East").approver is None


def test_out_of_office_routes_to_backup(db):
    rm = find_approver(db, "regional_manager", "Central").approver
    assert resolve_available(db, rm, DAY).approver.approver_id == "DIR"
    assert resolve_available(db, rm, date(2026, 10, 16)).approver.approver_id == "DIR"  # inclusive
    assert resolve_available(db, rm, date(2026, 10, 17)).approver.approver_id == "R2"   # back


def test_backup_chain_that_loops_returns_no_approver(db):
    result = resolve_available(db, db.approvers["A"], DAY)
    assert result.approver is None and "loops" in result.problem


def test_real_data_central_rm_is_covered_by_u04():
    from app.config import load_settings
    real = load_reporting_database(load_settings({}).reporting_dir)
    rm = find_approver(real, "regional_manager", "Central").approver
    assert rm.approver_id == "U02"
    assert resolve_available(real, rm, DAY).approver.approver_id == "U04"


# --- duplicates -------------------------------------------------------------------------------

T0 = datetime.fromisoformat("2026-10-12T08:00:00-05:00")
WINDOW = timedelta(hours=24)


def draft(draft_id, rfq, lines, at):
    return make_draft(lines, draft_id=draft_id, rfq_id=rfq).model_copy(update={"created_at": at})


def test_same_rfq_and_lines_within_window_is_duplicate_of_original():
    drafts = [
        draft("A", "R1", [("P1", 2), ("P2", 1)], T0),
        draft("B", "R1", [("P2", 1), ("P1", 2)], T0 + timedelta(hours=1)),  # order ignored
        draft("C", "R1", [("P1", 2), ("P2", 1)], T0 + timedelta(hours=20)),
    ]
    assert find_duplicates(drafts, WINDOW) == {"B": "A", "C": "A"}


@pytest.mark.parametrize("other", [
    draft("B", "R2", [("P1", 2)], T0 + timedelta(hours=1)),       # different RFQ
    draft("B", "R1", [("P1", 3)], T0 + timedelta(hours=1)),       # different quantity
    draft("B", "R1", [("P1", 2), ("P3", 1)], T0 + timedelta(hours=1)),  # extra line
    draft("B", "R1", [("P1", 2)], T0 + timedelta(hours=24, seconds=1)),  # outside 24 h
])
def test_not_duplicates(other):
    assert find_duplicates([draft("A", "R1", [("P1", 2)], T0), other], WINDOW) == {}


def test_exactly_24_hours_is_still_a_duplicate():
    drafts = [draft("A", "R1", [("P1", 2)], T0), draft("B", "R1", [("P1", 2)], T0 + WINDOW)]
    assert find_duplicates(drafts, WINDOW) == {"B": "A"}
