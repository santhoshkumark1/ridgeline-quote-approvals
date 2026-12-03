"""HTTP API for quote approvals.

Run:  uvicorn app.api:create_app --factory --port 8000

Access control (temporary): every request sends X-User-Id, which must be an approver_id in
reporting_db/approvers.csv. Roles come from that file. Every write attempt, allowed or refused,
is written to the audit log; reads are not audited.
"""

from __future__ import annotations

import time
from datetime import timedelta
from decimal import Decimal
from typing import Callable

import httpx
from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.config import Settings, load_settings
from app.models import Draft, DraftBatch
from app.processing import ReviewFlag, process_drafts
from app.reporting import Approver, ReportingDatabase, load_reporting_database
from app.stock import StockClient
from app.store import AuditEntry, QuoteRecord, QuoteStore, utc_now
from app.workflow import Decision, QuoteStatus, StepKind, StepStatus, WorkflowError


class ApiError(WorkflowError):
    def __init__(self, http_status: int, message: str):
        super().__init__(message)
        self.http_status = http_status


# --- response models --------------------------------------------------------------------------


class StepOut(BaseModel):
    step_no: int
    kind: StepKind
    required_role: str
    assigned_approver_id: str | None
    status: StepStatus
    decided_by: str | None
    decided_at: str | None
    reason: str | None


class QuoteOut(BaseModel):
    draft_id: str
    rfq_id: str
    customer_id: str
    prepared_by: str
    created_at: str
    status: QuoteStatus
    routing: str
    net_total: Decimal | None
    effective_discount_pct: Decimal | None
    approver_id: str | None
    required_role: str | None
    covering_for: str | None
    duplicate_of: str | None
    specialist_review_flags: list[ReviewFlag]
    steps: list[StepOut]
    processed_at: str
    updated_at: str

    @classmethod
    def of(cls, q: QuoteRecord) -> "QuoteOut":
        return cls(
            draft_id=q.draft_id, rfq_id=q.rfq_id, customer_id=q.customer_id, prepared_by=q.prepared_by,
            created_at=q.created_at, status=q.status, routing=str(q.routing), net_total=q.net_total,
            effective_discount_pct=q.effective_discount_pct, approver_id=q.approver_id,
            required_role=q.required_role,
            covering_for=q.primary_approver_id if q.primary_approver_id != q.approver_id else None,
            duplicate_of=q.duplicate_of, specialist_review_flags=q.specialist_review_flags,
            steps=[StepOut(**s.__dict__) for s in q.steps],
            processed_at=q.processed_at, updated_at=q.updated_at,
        )


class ProcessedDraftOut(BaseModel):
    draft_id: str
    outcome: str  # created | already_exists
    quote: QuoteOut


class ProcessOut(BaseModel):
    results: list[ProcessedDraftOut]


class AuditEntryOut(BaseModel):
    id: int
    actor_id: str
    action: str
    at: str
    status_before: str | None
    status_after: str | None
    details: dict

    @classmethod
    def of(cls, e: AuditEntry) -> "AuditEntryOut":
        return cls(id=e.id, actor_id=e.actor_id, action=e.action, at=e.at,
                   status_before=e.status_before, status_after=e.status_after, details=e.details)


class RejectIn(BaseModel):
    reason: str | None = None  # validated in the handler so a missing reason is audited too


# --- app --------------------------------------------------------------------------------------


def create_app(
    settings: Settings | None = None,
    *,
    stock_transport: httpx.BaseTransport | None = None,
    stock_sleep: Callable[[float], None] = time.sleep,
    clock=utc_now,
) -> FastAPI:
    settings = settings or load_settings()
    reporting: ReportingDatabase = load_reporting_database(settings.reporting_dir)
    store = QuoteStore(settings.db_path, clock=clock)
    store.init_schema()
    specialist_role = settings.rules.specialist_role

    app = FastAPI(title="Ridgeline quote approvals")

    @app.exception_handler(WorkflowError)
    async def _refused(_: Request, exc: WorkflowError):
        return JSONResponse(status_code=exc.http_status, content={"detail": str(exc)})

    def current_user(request: Request, x_user_id: str | None = Header(default=None)) -> Approver:
        user_id = (x_user_id or "").strip()
        if not user_id:
            error = ApiError(401, "X-User-Id header is required")
        elif user_id not in reporting.approvers:
            error = ApiError(403, f"unknown user {user_id}")
        else:
            return reporting.approvers[user_id]
        if request.method != "GET":  # a refused write attempt is still an action: audit it
            store.record_refusal(
                draft_id=request.path_params.get("draft_id"), actor_id=user_id or "anonymous",
                action=getattr(request.scope.get("endpoint"), "__name__", request.url.path), error=str(error), http_status=error.http_status,
            )
        raise error

    def refuse(draft_id: str | None, user: Approver, action: str, error: ApiError):
        store.record_refusal(draft_id=draft_id, actor_id=user.approver_id, action=action,
                             error=str(error), http_status=error.http_status)
        raise error

    @app.post("/drafts/process", response_model=ProcessOut)
    def process(batch: DraftBatch, user: Approver = Depends(current_user)) -> ProcessOut:
        if user.role != specialist_role:
            refuse(None, user, "process", ApiError(403, f"only a {specialist_role} can submit drafts"))
        ids = [d.draft_id for d in batch.drafts]
        if len(ids) != len(set(ids)):
            refuse(None, user, "process", ApiError(422, "draft_id values must be unique within a request"))

        with StockClient(settings.stock_api, transport=stock_transport, sleep=stock_sleep) as client:
            stock = client.get_stock(line.part_number for d in batch.drafts for line in d.lines)

        def route(new: list[Draft], prior: list[Draft]):
            return process_drafts(new, reporting, settings, stock, prior=prior)

        outcomes = store.ingest(
            batch.drafts, user.approver_id,
            timedelta(hours=float(settings.rules.duplicates.window_hours)), route,
            specialist_role=specialist_role,
        )
        return ProcessOut(results=[
            ProcessedDraftOut(draft_id=o.draft_id, outcome=o.outcome, quote=QuoteOut.of(store.get_quote(o.draft_id)))
            for o in outcomes
        ])

    @app.get("/quotes", response_model=list[QuoteOut])
    def list_quotes(status: QuoteStatus | None = None, approver_id: str | None = None,
                    _: Approver = Depends(current_user)) -> list[QuoteOut]:
        return [QuoteOut.of(q) for q in store.list_quotes(status=status, approver_id=approver_id)]

    @app.get("/quotes/{draft_id}", response_model=QuoteOut)
    def get_quote(draft_id: str, _: Approver = Depends(current_user)) -> QuoteOut:
        quote = store.get_quote(draft_id)
        if quote is None:
            raise ApiError(404, f"quote {draft_id} not found")
        return QuoteOut.of(quote)

    @app.post("/quotes/{draft_id}/approve", response_model=QuoteOut)
    def approve(draft_id: str, user: Approver = Depends(current_user)) -> QuoteOut:
        return QuoteOut.of(store.decide(draft_id, user, Decision.APPROVE, specialist_role=specialist_role))

    @app.post("/quotes/{draft_id}/reject", response_model=QuoteOut)
    def reject(draft_id: str, body: RejectIn | None = None,
               user: Approver = Depends(current_user)) -> QuoteOut:
        reason = ((body.reason if body else None) or "").strip()
        if not reason:
            refuse(draft_id, user, "reject", ApiError(422, "a reason is required to reject a quote"))
        return QuoteOut.of(store.decide(draft_id, user, Decision.REJECT,
                                        specialist_role=specialist_role, reason=reason))

    @app.get("/quotes/{draft_id}/audit", response_model=list[AuditEntryOut])
    def audit(draft_id: str, _: Approver = Depends(current_user)) -> list[AuditEntryOut]:
        if store.get_quote(draft_id) is None:
            raise ApiError(404, f"quote {draft_id} not found")
        return [AuditEntryOut.of(e) for e in store.audit_trail(draft_id)]

    @app.patch("/quotes/{draft_id}", status_code=501)
    def edit_quote(draft_id: str, user: Approver = Depends(current_user)):
        # Not implemented on purpose. A real edit (quantities, parts, discount or price, by a
        # person per rule 2) cannot just update fields, because every edit can change the outcome:
        #   1. re-price the draft from the reporting database (contract/list, expiry, discount),
        #   2. re-run the specialist checks (stock, extraction confidence, data freshness),
        #   3. re-route: the effective discount or net total may now need a different approver,
        #   4. reset approvals: cancel every existing sign-off and start again at the specialist
        #      step, since earlier approvals were given for different numbers,
        #   5. audit each changed field with its before and after values (rule 12),
        #   6. re-check duplicates, since the lines may now match (or stop matching) another draft.
        # Until that exists, an edit is refused, and the attempt is still recorded in the audit log.
        refuse(draft_id, user, "edit", ApiError(
            501, "editing quotes is not implemented: an edit must re-price, re-route and reset approvals"))

    return app
