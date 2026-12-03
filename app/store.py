"""SQLite store: quotes, approval steps and an append-only audit log.

Every write runs in a BEGIN IMMEDIATE transaction, which takes SQLite's write lock before
reading, so two people approving the same step at once are serialised: the second sees the step
already decided and is refused (409). Guarded UPDATEs (WHERE status = 'pending', version = ?)
back this up. Triggers make audit_log append-only and stop approval steps being attached to a
duplicate quote, even if application code tried.

This store never touches the reporting database or SAP.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterator, Sequence

from app.models import Draft
from app.processing import ReviewFlag, RoutingResult, Status
from app.reporting import Approver
from app.workflow import (
    Conflict, Decision, NotFound, QuoteStatus, Step, StepKind, StepStatus, WorkflowError,
    apply, authorize,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    draft_id              TEXT PRIMARY KEY,
    rfq_id                TEXT NOT NULL,
    customer_id           TEXT NOT NULL,
    prepared_by           TEXT NOT NULL,
    created_at            TEXT NOT NULL,              -- as received, with its offset
    created_at_utc        TEXT NOT NULL,              -- normalised, for comparisons
    draft_json            TEXT NOT NULL,
    routing               TEXT NOT NULL CHECK (routing IN ('specialist_only', 'approver_required', 'duplicate')),
    status                TEXT NOT NULL CHECK (status IN ('pending_specialist', 'pending_approver',
                                                          'approved', 'rejected', 'duplicate')),
    net_total             TEXT,
    effective_discount_pct TEXT,
    approver_id           TEXT,                       -- routed approver, backup already applied
    required_role         TEXT,
    primary_approver_id   TEXT,                       -- before backup substitution
    duplicate_of          TEXT REFERENCES quotes(draft_id),
    review_flags_json     TEXT NOT NULL,
    version               INTEGER NOT NULL DEFAULT 1,
    processed_at          TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    CHECK ((status = 'duplicate') = (routing = 'duplicate')),
    CHECK ((status = 'duplicate') = (duplicate_of IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS quotes_status ON quotes(status);
CREATE INDEX IF NOT EXISTS quotes_approver ON quotes(approver_id);
CREATE INDEX IF NOT EXISTS quotes_rfq ON quotes(rfq_id, created_at_utc);

CREATE TABLE IF NOT EXISTS approval_steps (
    draft_id              TEXT NOT NULL REFERENCES quotes(draft_id),
    step_no               INTEGER NOT NULL,
    kind                  TEXT NOT NULL CHECK (kind IN ('specialist', 'approver')),
    required_role         TEXT NOT NULL,
    assigned_approver_id  TEXT,
    status                TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled')),
    decided_by            TEXT,
    decided_at            TEXT,
    reason                TEXT,
    PRIMARY KEY (draft_id, step_no)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id              TEXT,                       -- no FK: refused actions on unknown ids are logged too
    actor_id              TEXT NOT NULL,
    action                TEXT NOT NULL,
    at                    TEXT NOT NULL,
    status_before         TEXT,
    status_after          TEXT,
    details_json          TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_by_quote ON audit_log(draft_id, id);

CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

CREATE TRIGGER IF NOT EXISTS no_steps_for_duplicates BEFORE INSERT ON approval_steps
WHEN (SELECT status FROM quotes WHERE draft_id = NEW.draft_id) = 'duplicate'
BEGIN SELECT RAISE(ABORT, 'duplicate quotes have no approval steps'); END;

CREATE TRIGGER IF NOT EXISTS duplicate_stays_duplicate BEFORE UPDATE OF status ON quotes
WHEN OLD.status = 'duplicate' AND NEW.status <> 'duplicate'
BEGIN SELECT RAISE(ABORT, 'a duplicate quote cannot enter the approval workflow'); END;
"""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _dec(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


@dataclass(frozen=True)
class QuoteRecord:
    draft_id: str
    rfq_id: str
    customer_id: str
    prepared_by: str
    created_at: str
    routing: Status
    status: QuoteStatus
    net_total: Decimal | None
    effective_discount_pct: Decimal | None
    approver_id: str | None
    required_role: str | None
    primary_approver_id: str | None
    duplicate_of: str | None
    specialist_review_flags: list[ReviewFlag]
    steps: list[Step]
    version: int
    processed_at: str
    updated_at: str


@dataclass(frozen=True)
class AuditEntry:
    id: int
    draft_id: str | None
    actor_id: str
    action: str
    at: str
    status_before: str | None
    status_after: str | None
    details: dict


@dataclass(frozen=True)
class IngestOutcome:
    draft_id: str
    outcome: str  # "created" or "already_exists"


RouteFn = Callable[[Sequence[Draft], Sequence[Draft]], list[RoutingResult]]


class QuoteStore:
    def __init__(self, path: Path | str, clock: Callable[[], datetime] = utc_now):
        self._path = str(path)
        self._clock = clock

    # --- plumbing -----------------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    def init_schema(self) -> None:
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        with self._read() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)

    def _audit(self, conn, *, draft_id, actor_id, action, before=None, after=None, details=None) -> None:
        conn.execute(
            "INSERT INTO audit_log (draft_id, actor_id, action, at, status_before, status_after, details_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (draft_id, actor_id, action, _iso(self._clock()), before, after,
             json.dumps(details or {}, default=str, sort_keys=True)),
        )

    # --- reads --------------------------------------------------------------------------------

    @staticmethod
    def _steps(conn, draft_id: str) -> list[Step]:
        rows = conn.execute(
            "SELECT * FROM approval_steps WHERE draft_id = ? ORDER BY step_no", (draft_id,)
        ).fetchall()
        return [Step(step_no=r["step_no"], kind=StepKind(r["kind"]), required_role=r["required_role"],
                     assigned_approver_id=r["assigned_approver_id"], status=StepStatus(r["status"]),
                     decided_by=r["decided_by"], decided_at=r["decided_at"], reason=r["reason"])
                for r in rows]

    def _record(self, conn, row) -> QuoteRecord:
        return QuoteRecord(
            draft_id=row["draft_id"], rfq_id=row["rfq_id"], customer_id=row["customer_id"],
            prepared_by=row["prepared_by"], created_at=row["created_at"],
            routing=Status(row["routing"]), status=QuoteStatus(row["status"]),
            net_total=_dec(row["net_total"]), effective_discount_pct=_dec(row["effective_discount_pct"]),
            approver_id=row["approver_id"], required_role=row["required_role"],
            primary_approver_id=row["primary_approver_id"], duplicate_of=row["duplicate_of"],
            specialist_review_flags=[ReviewFlag(**f) for f in json.loads(row["review_flags_json"])],
            steps=self._steps(conn, row["draft_id"]), version=row["version"],
            processed_at=row["processed_at"], updated_at=row["updated_at"],
        )

    def get_quote(self, draft_id: str) -> QuoteRecord | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM quotes WHERE draft_id = ?", (draft_id,)).fetchone()
            return self._record(conn, row) if row else None

    def list_quotes(self, status: QuoteStatus | None = None, approver_id: str | None = None) -> list[QuoteRecord]:
        sql, args = "SELECT * FROM quotes WHERE 1 = 1", []
        if status is not None:
            sql += " AND status = ?"
            args.append(str(status))
        if approver_id is not None:
            sql += " AND approver_id = ?"
            args.append(approver_id)
        with self._read() as conn:
            rows = conn.execute(sql + " ORDER BY created_at_utc, rowid", args).fetchall()
            return [self._record(conn, r) for r in rows]

    def audit_trail(self, draft_id: str) -> list[AuditEntry]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM audit_log WHERE draft_id = ? ORDER BY id", (draft_id,)).fetchall()
        return [AuditEntry(id=r["id"], draft_id=r["draft_id"], actor_id=r["actor_id"], action=r["action"],
                           at=r["at"], status_before=r["status_before"], status_after=r["status_after"],
                           details=json.loads(r["details_json"])) for r in rows]

    # --- writes -------------------------------------------------------------------------------

    def record_refusal(self, *, draft_id: str | None, actor_id: str, action: str, error: str, http_status: int) -> None:
        """Logs an action refused before reaching the workflow (e.g. unknown user)."""
        with self._write() as conn:
            self._audit(conn, draft_id=draft_id, actor_id=actor_id, action=f"{action}_refused",
                        details={"error": error, "http_status": http_status})

    def ingest(self, drafts: Sequence[Draft], actor_id: str, window: timedelta, route: RouteFn,
               *, specialist_role: str) -> list[IngestOutcome]:
        """Stores new drafts with their routing. Draft ids already stored are left untouched.

        Earlier stored drafts inside the duplicate window are passed to `route` as `prior`, so a
        resubmission in a later request is still caught as a duplicate.
        """
        with self._write() as conn:
            ids = [d.draft_id for d in drafts]
            marks = ",".join("?" * len(ids))
            existing = {r[0] for r in conn.execute(
                f"SELECT draft_id FROM quotes WHERE draft_id IN ({marks})", ids)} if ids else set()
            new = [d for d in drafts if d.draft_id not in existing]

            results: list[RoutingResult] = []
            if new:
                since = min(d.created_at for d in new) - window
                prior = [Draft.model_validate_json(r[0]) for r in conn.execute(
                    "SELECT draft_json FROM quotes WHERE created_at_utc >= ? ORDER BY created_at_utc, rowid",
                    (_iso(since),))]
                results = route(new, prior)

            for draft, result in zip(new, results, strict=True):
                self._insert(conn, draft, result, actor_id, specialist_role)
            for draft_id in ids:
                if draft_id in existing:
                    self._audit(conn, draft_id=draft_id, actor_id=actor_id, action="resubmission_ignored",
                                details={"reason": "draft_id already processed; nothing changed"})
        return [IngestOutcome(i, "already_exists" if i in existing else "created") for i in ids]

    def _insert(self, conn, draft: Draft, result: RoutingResult, actor_id: str, specialist_role: str) -> None:
        now = _iso(self._clock())
        duplicate = result.status is Status.DUPLICATE
        status = QuoteStatus.DUPLICATE if duplicate else QuoteStatus.PENDING_SPECIALIST
        flags = [f.model_dump() for f in result.specialist_review_flags]
        conn.execute(
            "INSERT INTO quotes (draft_id, rfq_id, customer_id, prepared_by, created_at, created_at_utc,"
            " draft_json, routing, status, net_total, effective_discount_pct, approver_id, required_role,"
            " primary_approver_id, duplicate_of, review_flags_json, processed_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (draft.draft_id, draft.rfq_id, draft.customer_id, draft.prepared_by,
             draft.created_at.isoformat(), _iso(draft.created_at), draft.model_dump_json(),
             str(result.status), str(status),
             None if result.net_total is None else str(result.net_total),
             None if result.effective_discount_pct is None else str(result.effective_discount_pct),
             result.approver_id, result.required_role, result.primary_approver_id, result.duplicate_of,
             json.dumps(flags), now, now),
        )
        steps: list[tuple] = []
        if not duplicate:  # rule 11: a duplicate never gets approval steps
            steps.append((1, StepKind.SPECIALIST, specialist_role, None))
            if result.status is Status.APPROVER_REQUIRED:
                steps.append((2, StepKind.APPROVER, result.required_role or "unresolved", result.approver_id))
        for step_no, kind, role, assigned in steps:
            conn.execute(
                "INSERT INTO approval_steps (draft_id, step_no, kind, required_role, assigned_approver_id, status)"
                " VALUES (?, ?, ?, ?, ?, 'pending')",
                (draft.draft_id, step_no, str(kind), role, assigned),
            )
        self._audit(
            conn, draft_id=draft.draft_id, actor_id=actor_id,
            action="marked_duplicate" if duplicate else "created", before=None, after=str(status),
            details={
                "routing": str(result.status),
                "net_total": result.net_total, "effective_discount_pct": result.effective_discount_pct,
                "approver_id": result.approver_id, "required_role": result.required_role,
                "covering_for": (result.primary_approver_id
                                 if result.primary_approver_id != result.approver_id else None),
                "duplicate_of": result.duplicate_of,
                "steps": [{"step_no": n, "kind": str(k), "required_role": r, "assigned_approver_id": a}
                          for n, k, r, a in steps],
                "specialist_review_flags": flags,
            },
        )

    def decide(self, draft_id: str, actor: Approver, decision: Decision, *,
               specialist_role: str, reason: str | None = None) -> QuoteRecord:
        refusal: WorkflowError | None = None
        with self._write() as conn:
            row = conn.execute("SELECT * FROM quotes WHERE draft_id = ?", (draft_id,)).fetchone()
            if row is None:
                refusal = NotFound(f"quote {draft_id} not found")
                self._audit(conn, draft_id=draft_id, actor_id=actor.approver_id, action=f"{decision}_refused",
                            details={"error": str(refusal), "http_status": refusal.http_status})
            else:
                status = QuoteStatus(row["status"])
                steps = self._steps(conn, draft_id)
                try:
                    step = authorize(status, steps, actor, specialist_role, row["duplicate_of"])
                except WorkflowError as exc:
                    refusal = exc
                    self._audit(conn, draft_id=draft_id, actor_id=actor.approver_id,
                                action=f"{decision}_refused", before=str(status), after=str(status),
                                details={"error": str(exc), "http_status": exc.http_status,
                                         "actor_role": actor.role})
                else:
                    self._apply(conn, row, steps, step, actor, decision, reason)
        if refusal is not None:
            raise refusal
        return self.get_quote(draft_id)

    def _apply(self, conn, row, steps: list[Step], step: Step, actor: Approver,
               decision: Decision, reason: str | None) -> None:
        now = _iso(self._clock())
        before = QuoteStatus(row["status"])
        new_status, changes = apply(decision, steps, step)
        step_changes = []
        for step_no, new_step_status in changes.items():
            acted = step_no == step.step_no
            updated = conn.execute(
                "UPDATE approval_steps SET status = ?, decided_by = ?, decided_at = ?, reason = ?"
                " WHERE draft_id = ? AND step_no = ? AND status = 'pending'",
                (str(new_step_status), actor.approver_id if acted else None, now,
                 reason if acted else "quote rejected at an earlier step", row["draft_id"], step_no),
            ).rowcount
            if updated != 1:
                raise Conflict(f"step {step_no} was decided concurrently")
            step_changes.append({"step_no": step_no, "before": "pending", "after": str(new_step_status)})
        updated = conn.execute(
            "UPDATE quotes SET status = ?, version = version + 1, updated_at = ?"
            " WHERE draft_id = ? AND version = ?",
            (str(new_status), now, row["draft_id"], row["version"]),
        ).rowcount
        if updated != 1:
            raise Conflict("quote was changed concurrently")
        self._audit(
            conn, draft_id=row["draft_id"], actor_id=actor.approver_id,
            action="approved_step" if decision is Decision.APPROVE else "rejected",
            before=str(before), after=str(new_status),
            details={"step_no": step.step_no, "step_kind": str(step.kind), "actor_role": actor.role,
                     "reason": reason, "steps": step_changes},
        )
