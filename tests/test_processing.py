import json
from datetime import datetime
from decimal import Decimal as D

import pytest

from app.batch import results_to_json
from app.config import PROJECT_ROOT
from app.drafts import load_drafts
from app.processing import RoutingResult, Status, process_drafts
from app.reporting import load_reporting_database
from app.stock import StockLookup, StockReading
from tests.conftest import make_settings

FIXTURE = json.loads((PROJECT_ROOT / "data" / "stock_fixture.json").read_text())


def fixture_lookup(unavailable=()):
    lookup = StockLookup()
    parts = {l.part_number for d in load_drafts(PROJECT_ROOT / "data" / "draft_quotes.json") for l in d.lines}
    for part in parts:
        if part in unavailable:
            lookup.unavailable[part] = "HTTP 503 service_unavailable after 4 attempt(s)"
        elif part in FIXTURE:
            raw = FIXTURE[part]
            lookup.readings[part] = StockReading(part, raw["warehouses"], datetime.fromisoformat(raw["as_of"]))
        else:
            lookup.not_found.add(part)
    return lookup


def run(stock=None):
    settings = make_settings()
    db = load_reporting_database(settings.reporting_dir)
    drafts = load_drafts(PROJECT_ROOT / "data" / "draft_quotes.json")
    return {r.draft_id: r for r in process_drafts(drafts, db, settings, stock or fixture_lookup())}


def reasons(result):
    return [(f.line, f.reason.split(":")[0]) for f in result.specialist_review_flags]


@pytest.fixture(scope="module")
def results():
    return run()


def test_results_keep_draft_order():
    drafts = load_drafts(PROJECT_ROOT / "data" / "draft_quotes.json")
    assert list(run()) == [d.draft_id for d in drafts]


@pytest.mark.parametrize("draft_id, status, approver", [
    ("DQ-24101", Status.SPECIALIST_ONLY, None),
    ("DQ-24102", Status.APPROVER_REQUIRED, "U01"),   # 18%, West RM
    ("DQ-24103", Status.APPROVER_REQUIRED, "U05"),   # contract prices push it to 26.22% -> VP
    ("DQ-24104", Status.APPROVER_REQUIRED, "U05"),
    ("DQ-24105", Status.SPECIALIST_ONLY, None),
    ("DQ-24106", Status.APPROVER_REQUIRED, "U04"),   # >= $25k, Central RM U02 out -> backup U04
    ("DQ-24107", Status.APPROVER_REQUIRED, "U01"),   # 15.38%
    ("DQ-24108", Status.SPECIALIST_ONLY, None),
    ("DQ-24109", Status.APPROVER_REQUIRED, "U04"),   # 18.36%, Central RM out
    ("DQ-24110", Status.DUPLICATE, None),
])
def test_sample_routing(results, draft_id, status, approver):
    assert (results[draft_id].status, results[draft_id].approver_id) == (status, approver)


def test_sample_specialist_review_flags(results):
    assert reasons(results["DQ-24101"]) == []
    assert reasons(results["DQ-24103"]) == [(3, "stock_part_not_found")]
    assert reasons(results["DQ-24104"]) == [(1, "stale_stock_reading")]
    assert reasons(results["DQ-24105"]) == [(3, "low_extraction_confidence")]
    assert reasons(results["DQ-24107"]) == [(1, "contract_expired")]
    assert reasons(results["DQ-24108"]) == [(1, "out_of_stock")]
    assert reasons(results["DQ-24109"]) == [(3, "low_extraction_confidence"), (6, "stale_stock_reading")]


def test_duplicate_points_at_original_and_gets_no_approver(results):
    dup = results["DQ-24110"]
    assert (dup.duplicate_of, dup.approver_id, dup.specialist_review_flags) == ("DQ-24102", None, [])
    assert results["DQ-24102"].duplicate_of is None


def test_stock_api_down_flags_quote_without_guessing(results):
    r = run(fixture_lookup(unavailable={"RL104165", "RL134671"}))["DQ-24101"]
    assert reasons(r) == [(None, "stock_unavailable")]
    assert "RL104165, RL134671" in r.specialist_review_flags[0].reason
    assert r.status == Status.SPECIALIST_ONLY  # routing still happens; the specialist confirms stock


def test_json_has_seven_fields_in_order_and_two_decimal_numbers():
    result = RoutingResult(draft_id="D", status=Status.APPROVER_REQUIRED, net_total=D("47652"),
                           effective_discount_pct=D("5.5"), approver_id="U04",
                           specialist_review_flags=[], duplicate_of=None)
    text = results_to_json([result])
    assert '"net_total": 47652.00' in text and '"effective_discount_pct": 5.50' in text
    assert list(json.loads(text)[0]) == [
        "draft_id", "status", "net_total", "effective_discount_pct", "approver_id",
        "specialist_review_flags", "duplicate_of",
    ]


def test_json_nulls_for_missing_totals():
    result = RoutingResult(draft_id="D", status=Status.APPROVER_REQUIRED, net_total=None,
                           effective_discount_pct=None, approver_id=None, duplicate_of=None,
                           specialist_review_flags=[{"line": None, "reason": "price_missing: x"}])
    parsed = json.loads(results_to_json([result]))[0]
    assert parsed["net_total"] is None
    assert parsed["specialist_review_flags"] == [{"line": None, "reason": "price_missing: x"}]
