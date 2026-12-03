import json
import sqlite3
import threading
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import PROJECT_ROOT
from app.workflow import Conflict, Decision, WorkflowError
from tests.conftest import make_settings

FIXTURE = json.loads((PROJECT_ROOT / "data" / "stock_fixture.json").read_text())
DRAFTS = json.loads((PROJECT_ROOT / "data" / "draft_quotes.json").read_text())["drafts"]
BY_ID = {d["draft_id"]: d for d in DRAFTS}


def stock_handler(request):
    parts = request.url.params["part_numbers"].split(",")
    return httpx.Response(200, json={"items": [FIXTURE[p] for p in parts if p in FIXTURE],
                                     "not_found": [p for p in parts if p not in FIXTURE]})


@pytest.fixture
def settings(tmp_path):
    return replace(make_settings(), db_path=tmp_path / "quotes.db")


@pytest.fixture
def api(settings):
    app = create_app(settings, stock_transport=httpx.MockTransport(stock_handler), stock_sleep=lambda s: None)
    client = TestClient(app)
    client.app_settings = settings
    return client


def as_user(user):
    return {"X-User-Id": user}


def process(api, drafts=DRAFTS, user="S01"):
    return api.post("/drafts/process", json={"drafts": drafts}, headers=as_user(user))


@pytest.fixture
def loaded(api):
    assert process(api).status_code == 200
    return api


def approve(api, draft_id, user):
    return api.post(f"/quotes/{draft_id}/approve", headers=as_user(user))


def reject(api, draft_id, user, reason=None):
    body = None if reason is None else {"reason": reason}
    return api.post(f"/quotes/{draft_id}/reject", json=body, headers=as_user(user))


def audit(api, draft_id):
    return api.get(f"/quotes/{draft_id}/audit", headers=as_user("S01")).json()


# --- processing -------------------------------------------------------------------------------


def test_process_creates_quotes_with_steps(api):
    body = process(api).json()["results"]
    assert [r["draft_id"] for r in body] == [d["draft_id"] for d in DRAFTS]
    assert all(r["outcome"] == "created" for r in body)
    quotes = {r["draft_id"]: r["quote"] for r in body}

    assert [s["kind"] for s in quotes["DQ-24101"]["steps"]] == ["specialist"]
    q = quotes["DQ-24106"]
    assert (q["status"], q["approver_id"], q["covering_for"], q["required_role"]) == \
        ("pending_specialist", "U04", "U02", "regional_manager")
    assert [(s["kind"], s["assigned_approver_id"]) for s in q["steps"]] == [("specialist", None), ("approver", "U04")]
    assert quotes["DQ-24103"]["net_total"] == "728.80"


def test_duplicate_gets_no_steps_and_points_at_original(loaded):
    q = loaded.get("/quotes/DQ-24110", headers=as_user("S01")).json()
    assert (q["status"], q["duplicate_of"], q["steps"]) == ("duplicate", "DQ-24102", [])
    assert [e["action"] for e in audit(loaded, "DQ-24110")] == ["marked_duplicate"]


def test_duplicate_in_a_later_request_is_still_caught(api):
    process(api, [BY_ID["DQ-24102"]])
    q = process(api, [BY_ID["DQ-24110"]]).json()["results"][0]["quote"]
    assert (q["status"], q["duplicate_of"], q["steps"]) == ("duplicate", "DQ-24102", [])


def test_reprocessing_the_same_draft_changes_nothing(loaded):
    again = process(loaded, [BY_ID["DQ-24102"]]).json()["results"][0]
    assert again["outcome"] == "already_exists"
    assert len(again["quote"]["steps"]) == 2
    assert [e["action"] for e in audit(loaded, "DQ-24102")] == ["created", "resubmission_ignored"]


def test_only_a_specialist_can_submit_drafts(api):
    assert process(api, user="U01").status_code == 403


def test_duplicate_draft_ids_in_one_request_are_rejected(api):
    assert process(api, [BY_ID["DQ-24101"], BY_ID["DQ-24101"]]).status_code == 422


# --- identity ---------------------------------------------------------------------------------


def test_missing_or_unknown_user_is_refused_and_audited(loaded):
    assert loaded.post("/quotes/DQ-24101/approve").status_code == 401
    assert approve(loaded, "DQ-24101", "X99").status_code == 403
    refused = [(e["actor_id"], e["action"]) for e in audit(loaded, "DQ-24101")[1:]]
    assert refused == [("anonymous", "approve_refused"), ("X99", "approve_refused")]
    assert loaded.get("/quotes", headers=as_user("X99")).status_code == 403


# --- sign-off order and roles -----------------------------------------------------------------


def test_full_two_step_approval(loaded):
    assert approve(loaded, "DQ-24102", "S02").json()["status"] == "pending_approver"
    final = approve(loaded, "DQ-24102", "U01").json()
    assert final["status"] == "approved"
    assert [(s["status"], s["decided_by"]) for s in final["steps"]] == [("approved", "S02"), ("approved", "U01")]


def test_manager_cannot_approve_before_specialist(loaded):
    r = approve(loaded, "DQ-24105", "S01")  # specialist-only quote, for contrast
    assert r.json()["status"] == "approved"

    r = approve(loaded, "DQ-24109", "U04")  # has a low-confidence line; specialist must look first
    assert r.status_code == 409
    assert "specialist must sign off" in r.json()["detail"]
    assert loaded.get("/quotes/DQ-24109", headers=as_user("S01")).json()["status"] == "pending_specialist"


def test_vp_cannot_take_the_specialist_step(loaded):
    assert approve(loaded, "DQ-24101", "U05").status_code == 403


@pytest.mark.parametrize("user", ["U02", "U01", "U05", "S03"])
def test_only_the_routed_approver_after_backup_can_approve(loaded, user):
    approve(loaded, "DQ-24106", "S01")
    r = approve(loaded, "DQ-24106", user)  # U02 is out of office; U04 covers
    assert r.status_code == 403 and "only U04" in r.json()["detail"]
    assert approve(loaded, "DQ-24106", "U04").json()["status"] == "approved"


def test_approving_twice_is_refused(loaded):
    approve(loaded, "DQ-24102", "S01")
    again = approve(loaded, "DQ-24102", "S01")
    assert again.status_code == 409 and "already signed" in again.json()["detail"]
    approve(loaded, "DQ-24102", "U01")
    again = approve(loaded, "DQ-24102", "U01")
    assert again.status_code == 409 and "already approved" in again.json()["detail"]
    q = loaded.get("/quotes/DQ-24102", headers=as_user("S01")).json()
    assert [s["decided_by"] for s in q["steps"]] == ["S01", "U01"]


def test_duplicate_cannot_be_approved_or_rejected(loaded):
    assert approve(loaded, "DQ-24110", "S01").status_code == 409
    assert reject(loaded, "DQ-24110", "S01", "no").status_code == 409
    assert loaded.get("/quotes/DQ-24110", headers=as_user("S01")).json()["steps"] == []


# --- reject -----------------------------------------------------------------------------------


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_reject_requires_a_reason(loaded, reason):
    r = reject(loaded, "DQ-24105", "S01", reason)
    assert r.status_code == 422
    assert audit(loaded, "DQ-24105")[-1]["action"] == "reject_refused"
    assert loaded.get("/quotes/DQ-24105", headers=as_user("S01")).json()["status"] == "pending_specialist"


def test_reject_closes_the_quote_and_cancels_later_steps(loaded):
    q = reject(loaded, "DQ-24109", "S02", "line 3 part number unclear; customer to confirm").json()
    assert q["status"] == "rejected"
    assert [s["status"] for s in q["steps"]] == ["rejected", "cancelled"]
    assert q["steps"][0]["reason"] == "line 3 part number unclear; customer to confirm"
    assert approve(loaded, "DQ-24109", "U04").status_code == 409


# --- listing ----------------------------------------------------------------------------------


def test_list_filters_by_status_and_approver(loaded):
    get = lambda **params: [q["draft_id"] for q in loaded.get("/quotes", params=params, headers=as_user("U04")).json()]
    assert get(approver_id="U04") == ["DQ-24106", "DQ-24109"]
    assert get(status="duplicate") == ["DQ-24110"]
    approve(loaded, "DQ-24106", "S01")
    assert get(status="pending_approver", approver_id="U04") == ["DQ-24106"]
    assert len(get()) == 10
    assert loaded.get("/quotes", params={"status": "bogus"}, headers=as_user("S01")).status_code == 422


def test_unknown_quote_is_404(loaded):
    assert loaded.get("/quotes/NOPE", headers=as_user("S01")).status_code == 404
    assert loaded.get("/quotes/NOPE/audit", headers=as_user("S01")).status_code == 404
    assert approve(loaded, "NOPE", "S01").status_code == 404


# --- audit ------------------------------------------------------------------------------------


def test_audit_records_who_what_when_and_status_change(loaded):
    approve(loaded, "DQ-24102", "U01")  # refused: specialist first
    approve(loaded, "DQ-24102", "S01")
    approve(loaded, "DQ-24102", "U01")
    trail = audit(loaded, "DQ-24102")
    assert [(e["actor_id"], e["action"], e["status_before"], e["status_after"]) for e in trail] == [
        ("S01", "created", None, "pending_specialist"),
        ("U01", "approve_refused", "pending_specialist", "pending_specialist"),
        ("S01", "approved_step", "pending_specialist", "pending_approver"),
        ("U01", "approved_step", "pending_approver", "approved"),
    ]
    assert all(e["at"].endswith("+00:00") for e in trail)
    assert trail[0]["details"]["approver_id"] == "U01"
    assert trail[2]["details"]["steps"] == [{"step_no": 1, "before": "pending", "after": "approved"}]


def test_audit_log_is_append_only(loaded):
    conn = sqlite3.connect(loaded.app_settings.db_path)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE audit_log SET actor_id = 'someone else'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM audit_log")


def test_database_refuses_steps_for_a_duplicate(loaded):
    conn = sqlite3.connect(loaded.app_settings.db_path)
    with pytest.raises(sqlite3.DatabaseError, match="duplicate"):
        conn.execute("INSERT INTO approval_steps (draft_id, step_no, kind, required_role, status)"
                     " VALUES ('DQ-24110', 1, 'specialist', 'quote_specialist', 'pending')")
    with pytest.raises(sqlite3.DatabaseError, match="duplicate"):
        conn.execute("UPDATE quotes SET status = 'pending_specialist' WHERE draft_id = 'DQ-24110'")


# --- edit stub --------------------------------------------------------------------------------


def test_edit_is_not_implemented_and_attempt_is_audited(loaded):
    r = loaded.patch("/quotes/DQ-24101", json={"proposed_discount_pct": 40}, headers=as_user("S01"))
    assert r.status_code == 501
    assert audit(loaded, "DQ-24101")[-1]["action"] == "edit_refused"


# --- concurrency ------------------------------------------------------------------------------


def test_concurrent_approvals_give_exactly_one_sign_off(loaded):
    from app.reporting import load_reporting_database
    from app.store import QuoteStore

    settings = loaded.app_settings
    approvers = load_reporting_database(settings.reporting_dir).approvers
    store = QuoteStore(settings.db_path)
    barrier = threading.Barrier(3)
    outcomes = []

    def attempt(user):
        barrier.wait()
        try:
            store.decide("DQ-24101", approvers[user], Decision.APPROVE, specialist_role="quote_specialist")
            outcomes.append("ok")
        except WorkflowError as exc:
            outcomes.append(type(exc).__name__)

    threads = [threading.Thread(target=attempt, args=(u,)) for u in ("S01", "S02", "S03")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["Conflict", "Conflict", "ok"]
    steps = loaded.get("/quotes/DQ-24101", headers=as_user("S01")).json()["steps"]
    assert len(steps) == 1 and steps[0]["status"] == "approved"
