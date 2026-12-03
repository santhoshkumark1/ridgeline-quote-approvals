# Ridgeline Quote Approvals

A service that takes draft quotes from the extraction team, prices them from Ridgeline's reporting
database, checks stock, and routes each quote to the right people for sign-off. It follows the
policy in [data/approval_rules.md](data/approval_rules.md). The approval thresholds live in
[config/approval_rules.json](config/approval_rules.json).

It never writes to SAP or to the reporting database. It only reads them.

## How to run

You need Python 3.11 or later.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 1. Start the mock stock API (its own terminal). The real default fails 10% of requests;
#    set the failure rate to 0 while developing.
cd data && MOCK_FAILURE_RATE=0 python mock_stock_api.py      # http://localhost:8080

# 2a. Batch: route all 10 sample drafts and write outputs/routing_results.json
python -m app.batch

# 2b. Or run the service
uvicorn app.api:create_app --factory --port 8000

# Tests (the stock API is mocked in-process; nothing needs to be running)
pytest
```

**Configuration.** All settings are environment variables. Every one has a default, so you don't
need to set any to run locally. [.env.example](.env.example) lists their names, and
[app/config.py](app/config.py) gives each one's meaning and default. The app does not load a
`.env` file itself, so export the variables or run `set -a; source .env; set +a`. The reference
time defaults to **Mon 12 Oct 2026, 09:30 Central** (`RIDGELINE_REFERENCE_TIME`).

**Calling the API.** Every request needs an `X-User-Id` header that matches an `approver_id` in
`reporting_db/approvers.csv`.

| Method | Path | Who |
|---|---|---|
| `POST` | `/drafts/process` (body: same shape as `draft_quotes.json`) | quote specialist |
| `GET` | `/quotes?status=&approver_id=` | any known user |
| `GET` | `/quotes/{draft_id}` | any known user |
| `POST` | `/quotes/{draft_id}/approve` | specialist for step 1, routed approver for step 2 |
| `POST` | `/quotes/{draft_id}/reject` (body: `{"reason": "..."}`, required) | same as approve |
| `GET` | `/quotes/{draft_id}/audit` | any known user |
| `PATCH` | `/quotes/{draft_id}` | returns **501** (see [What is stubbed](#what-is-stubbed)) |

```bash
curl -X POST localhost:8000/drafts/process -H 'X-User-Id: S01' \
     -H 'Content-Type: application/json' -d @data/draft_quotes.json
curl -X POST localhost:8000/quotes/DQ-24106/approve -H 'X-User-Id: S01'   # specialist first
curl -X POST localhost:8000/quotes/DQ-24106/approve -H 'X-User-Id: U04'   # backup for U02
curl localhost:8000/quotes/DQ-24106/audit -H 'X-User-Id: S01'
```

## Approach

### Key decision: uncertain data always goes to a person

The service never guesses and never quietly takes the easy path. When something is missing,
stale or doubtful, the quote is still processed but carries a **specialist review flag** naming
the line and the reason. When the problem stops us working out who must approve, the quote is
held for a person instead of being sent to "specialist only".

| Situation | What happens |
|---|---|
| Contract price expired | List price used, line flagged (rule 4) |
| Part or list price missing, unknown customer, conflicting contracts | Line flagged; **totals left empty**; quote marked `cannot_route` and held for a person |
| Extraction confidence below 0.85 | Line flagged |
| Part not in stock API, or zero stock in every warehouse | Line flagged: the specialist decides backorder, substitute or remove |
| Stock reading over 24 h old, or reporting export over 36 h old | Flagged: data must be confirmed |
| Stock API still failing after retries | Quote flagged `stock_unavailable`; no stock figure is invented, and routing continues |
| No regional manager for the region, two of them, or the whole backup chain out of office | No approver is picked; flagged `no_approver` / `no_available_approver` |

### Pricing ([app/pricing.py](app/pricing.py))

- Uses the customer's contract price if one is valid on the reference date (Central time,
  `valid_from` <= today <= `valid_to`). Otherwise uses the list price.
- The draft's `proposed_discount_pct` is applied on top of whichever price was used.
- All money is `Decimal`. Each line's net is rounded half-up to the cent, and the totals are sums
  of those rounded lines.
- Effective discount = 1 - net total / total at list price. Routing compares the **exact** value,
  so 15.004% counts as over 15%. The 2-decimal figure is for display only.

### Stock ([app/stock.py](app/stock.py))

- All parts are read through the batch endpoint, at most 50 per call.
- 503 responses, timeouts and connection errors are retried with exponential backoff. The service
  respects `retry_after_seconds` (or the `Retry-After` header), and every wait is capped. The
  number of retries and the cap are configurable.
- Other errors and malformed replies are not retried. The affected parts are reported as
  unavailable, and the batch never crashes.

### Routing ([app/routing.py](app/routing.py), thresholds in [config/approval_rules.json](config/approval_rules.json))

| Effective discount / net total | Approver after the specialist |
|---|---|
| 15% or less **and** under $25,000 | none (quote specialist only) |
| over 15% up to 25%, **or** $25,000 or more | regional manager for the customer's region |
| over 25% | VP of Sales (wins over the manager rule) |

- Approvers are looked up by **role and region** from `approvers.csv`. No approver ID is
  hard-coded.
- If the approver is out of office on the reference date, the quote goes to their
  `backup_approver_id`, following the chain if needed. A chain that loops, ends, or names someone
  unknown is flagged instead.

### Duplicates and sign-off

- **Duplicates.** A draft is a duplicate if a draft received in the previous 24 hours has the same
  `rfq_id` and the same lines (part, quantity and unit, in any order). It is marked `duplicate`,
  with `duplicate_of` set to the original. It never gets approval steps: the database rejects
  them through a trigger. Earlier stored drafts are checked as well, so a resubmission in a later
  request is still caught.
- **Sign-off.** Step 1 is always a quote specialist. Step 2, when routing requires it, is the
  routed approver only. The approver cannot act until the specialist has signed. Each person can
  sign at most one step of a quote. Approving twice gets a 409, and rejecting requires a reason.
- **Audit.** Every write is recorded in an append-only audit log: who, what, when, the status
  before and after, and details. This includes refused attempts.

## Reliability

- **Failures are flagged, not blocking.** A failing stock API, stale data or a missing price marks
  the quote for a person. It does not stop the batch or produce a guessed value.
- **No double approvals.** Every write runs in a `BEGIN IMMEDIATE` SQLite transaction, backed by
  guarded updates (`WHERE status = 'pending'`, plus a version check). A test with three
  specialists approving at once gets exactly one success.
- **Tamper-resistant audit.** Database triggers reject any `UPDATE` or `DELETE` on `audit_log`.
- **Idempotent ingest.** Re-sending a draft ID that is already stored changes nothing, and the
  resubmission is logged.
- **Read-only sources.** The reporting export is opened read-only and loaded into immutable
  structures. A malformed export fails loudly at load time.
- **Tests.** 132 tests (`pytest`) cover:
  - every routing tier and its boundaries (15%, 25%, $25,000);
  - the VP rule winning over the manager rule;
  - backups, duplicates and stock retry behaviour;
  - routing edge cases and the access-control rules;
  - the concurrency race.

## What is stubbed

- **Editing a quote:** `PATCH /quotes/{id}` returns **501**. A real edit would re-price the quote,
  re-run the checks, re-route it, reset every approval, record the before and after value of each
  changed field, and re-check for duplicates. The comment in [app/api.py](app/api.py) explains
  this.
- **Authentication:** a plain `X-User-Id` header checked against `approvers.csv`. There is no real
  identity check.
- **Clock:** pricing, freshness and out-of-office checks use a fixed reference time. The audit log
  uses the real clock.
- **Storage:** SQLite on a single node.
- **Not built yet:**
  - notifications to approvers;
  - re-routing a quote that is held with no approver;
  - assigning a specific specialist (any specialist can take step 1, including whoever prepared
    the draft);
  - sending approved quotes anywhere.
- **Out-of-office timing:** checked when the quote is routed, not again when the approver acts.

## Production

```mermaid
flowchart LR
    subgraph ridgeline["Ridgeline systems: read-only to this service"]
        SAP[(SAP)]
        RDB[(Reporting DB<br/>nightly export 02:00 CT)]
        STOCK[Stock API<br/>hourly snapshot]
        SAP -- nightly export --> RDB
    end

    EXT[Extraction service] -- draft quotes --> SVC
    USERS[Specialists, managers, VP] -- "approve / reject (SSO)" --> SVC

    SVC[Quote approval service<br/>FastAPI]
    SVC -- read prices, customers, approvers --> RDB
    SVC -- "GET /v1/stock (batch, retries)" --> STOCK
    SVC <--> DB[(Approvals DB<br/>quotes, steps, append-only audit)]
    SVC -- metrics, logs --> MON[Monitoring]

    NOTE["No writes to SAP or the reporting DB"]:::note
    SVC ~~~ NOTE
    classDef note fill:#fff4e5,stroke:#e0a040,color:#333
```

**Deployment**
- Package it as one container running uvicorn behind the internal load balancer. Secrets and
  settings come from environment variables in the platform's secret store.
- Move from SQLite to Postgres before running more than one instance, using row locks in place of
  `BEGIN IMMEDIATE`. Keep the audit table insert-only through database grants as well as
  triggers.
- Mount the reporting export read-only, and reload it after the 02:00 refresh.
- Back up the approvals DB, since the audit log is the record of every approval.

**Monitoring**
- Alert when the reporting export is more than 24 hours old, before it reaches the 36-hour limit
  and every quote gets flagged.
- Track the stock API error rate, retry counts and `stock_unavailable` flags.
- Count quotes held with `cannot_route`, `no_approver` or `no_available_approver`. Each one is
  stuck until a person acts.
- Track the age of pending quotes per approver, to catch out-of-office gaps and slow sign-offs.
- Add a `/health` endpoint that checks the database, the export age and stock API reachability.

**When the rules change**
- Thresholds and roles are edited in `config/approval_rules.json`, which is validated at startup
  (for example, tiers must ascend). Changes go through code review and take effect on restart.
- New rules apply only to newly processed quotes. Quotes already routed keep their approver.
- Next step: record the rules version on each quote and in its audit entry, so every decision can
  be traced to the policy in force at the time.

**With two more weeks**
- Real authentication (SSO/OIDC), with roles taken from the directory instead of a CSV.
- The edit flow: re-price, re-route, reset approvals, and an audit entry with each field's before
  and after value.
- Postgres with migrations, plus notifications to approvers (email or Teams).
- Re-routing for held quotes, and re-checking out-of-office at the moment an approver acts.
- Specialist assignment, and a decision on whether whoever prepared a draft may sign it off.
- Stock: a short-lived cache and a circuit breaker. Also flag orders no single warehouse can fill,
  and stock competing across quotes.
- A small review UI that shows flagged lines next to the source request.
