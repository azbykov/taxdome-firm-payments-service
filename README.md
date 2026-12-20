# Bulk payments service

`POST /bulk_payments` moves money from one firm to one or more firms in a single
all-or-nothing database transaction. It is built to stay correct when several
load-balanced instances handle requests for the same firms at the same time.

**Stack:** Python 3.13, FastAPI, SQLAlchemy 2 Core (no ORM), psycopg 3, Alembic,
PostgreSQL 18, pytest. Docker Compose runs the whole system: PostgreSQL, a one-off
`migrate` service, two application instances and nginx in front of them.

## Run it

**Requirements:** Docker with Compose v2, `make`. For the tests also
[uv](https://docs.astral.sh/uv/) (it installs Python 3.13 and the dependencies).

```bash
make up
```

This builds the image and starts everything; the service answers on
<http://localhost:8080> (`APP_PORT` changes it). PostgreSQL is published on port
55432 (`DB_HOST_PORT`) so it does not clash with a local PostgreSQL on 5432.
`migrate` applies the schema and adds the three demo firms from the task.

Send the sample request from the task and see the balances:

```bash
make reset
```

```bash
make sample
```

```
POST http://localhost:8080/bulk_payments  (examples/sample_request.json)
HTTP 201
(empty body)

Balances:
        firm         |  balance   | balance_cents
---------------------+------------+---------------
 Pinecrest CPA Group | $36,748.75 |       3674875
 Lopez Bookkeeping   | $1,700.75  |        170075
 Nair Tax Services   | $14,050.50 |       1405050
```

`make reset` puts the demo data back to the state in the task; running
`make sample` again applies the batch again (see "Assumptions": there is no
idempotency).

| Command | What it does |
|---|---|
| `make up` / `make down` | start / stop the system; the database volume is kept |
| `make clean` | stop the system and delete the database volume |
| `make logs` | follow the request logs of both instances |
| `make seed` | add missing demo firms, keep existing data |
| `make reset` | delete all firms and payments, then seed the task's state |
| `make sample` | send `examples/sample_request.json`, print the balances |

## Verify it

```bash
make install
```

```bash
make db-up
```

```bash
make test
```

`make test` runs about 450 unit, integration and concurrency tests against the
PostgreSQL from compose. Each test session creates its own throwaway database
(`payments_test_<random>`), migrates it with Alembic, and drops it at the end;
the `payments` database is not touched.

With the full system up (`make up`), `make test-compose` also runs tests through
nginx against both instances. **It resets the demo data in `payments`.**

| Folder | What it covers |
|---|---|
| `tests/unit` | amount parsing, schema validation, aggregation, error mapping, settings |
| `tests/integration` | HTTP contract, transaction, rollback on a failed step, timeouts, deadlock retries, unknown COMMIT outcome, request log |
| `tests/concurrency` | real parallel transactions on two engines (two "instances"): double spend, opposite and cyclic transfers, random load |
| `tests/compose` | through nginx: requests reach both instances, 100 parallel requests, one instance killed under load, `make sample` |

The guarantees that the database provides (locking, rollback) were also checked
by mutation: break the mechanism on purpose (drop `FOR UPDATE`, lock the payer
before the payees, commit after the debit, retry every error...) and see the
tests go red. None of those changes is committed.

## The solution

### API

```
POST /bulk_payments
Content-Type: application/json

{
  "payer_firm_uuid": "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41",
  "payments": [
    {"amount": "6250", "payee_firm_uuid": "e5f18b3c-...", "description": "Overflow returns, August 2026"}
  ]
}
```

On success: `201 Created` with an empty body, sent only after COMMIT.
Errors have the body
`{"error": {"code": "...", "message": "...", "details": [...]}}`
(`details` only for field errors, with the path of each field). Balances are
never shown in errors.

A failed request ends in one of two ways, and the client must tell them apart:

* **Rejected, nothing changed.** Every 4xx, 503 and 500 `internal_error`.
  Either the database was never touched, or the transaction was rolled back
  before COMMIT. The same request can be sent again safely.
* **Outcome unknown, the batch may have been applied.** 500
  `commit_outcome_unknown`: the connection failed during COMMIT, so the service
  cannot know whether PostgreSQL committed. The batch is then either applied in
  full or not at all, never in part. A test covers both sides: COMMIT went
  through and only the answer was lost, and COMMIT never happened. The same
  applies when the answer does not come from the service at all: nginx 502 or
  504 because an instance died mid-request, or a client-side timeout. **Do not
  resend such a batch blindly**: check the balances or the payments first, since
  a resend pays twice if the first one went through (there is no idempotency
  key yet, see "Possible improvements").

The first check that fails decides the answer:

| Status | `code` | When | Changed? |
|---|---|---|---|
| 415 | `unsupported_media_type` | `Content-Type` is not `application/json`, optionally with `charset=utf-8` (case does not matter) | no |
| 413 | `payload_too_large` | the body is over 1 MiB (counted while reading, not from `Content-Length`) | no |
| 400 | `invalid_json` | not valid UTF-8 JSON (`NaN`/`Infinity` included) | no |
| 422 | `validation_error` | wrong shape, unknown fields, 0 or more than 1000 payments, bad UUID, `description` over 1000 characters or with NUL, bad `amount` format, zero amount | no |
| 422 | `amount_out_of_range` | an amount, the batch total or a payee's new balance is over 2 147 483 647 cents | no |
| 422 | `self_payment` | the payer is also a payee | no |
| 422 | `unknown_firm` | the payer or a payee does not exist | no (rolled back) |
| 422 | `insufficient_funds` | the payer's balance does not cover the whole batch | no (rolled back) |
| 503 | `service_unavailable` | no free database connection within 2 s (`DB_POOL_TIMEOUT_MS`), lock wait over 2 s, statement over 5 s, deadlock still there after 4 attempts, or the database is unreachable before COMMIT | no (rolled back or never started) |
| 500 | `internal_error` | any other error before COMMIT; the traceback goes only to the log | no (rolled back) |
| 500 | `commit_outcome_unknown` | the connection failed during COMMIT | **unknown**: all or nothing |

`amount` is a string of ASCII digits with up to two decimals: `"300"`, `"5800.5"`,
`"0.5"` and `"1.50"` are fine; `".5"`, `"5."`, `"007"`, `"1e3"`, `"-5"`, `" 10"`
and JSON numbers are rejected. It is turned into integer cents without floats.
UUIDs must have dashes and are lower-cased before use.

### Request path

1. Content-Type, size, JSON, schema, amounts: all without the database.
2. Batch checks without the database: total within range, no self payment.
   Credits are summed per payee (a payee may appear more than once).
3. One transaction (`app/service.py`):
   1. `SET LOCAL lock_timeout = 2s`, `SET LOCAL statement_timeout = 5s`.
   2. **One** `SELECT id, uuid, balance_cents FROM firms WHERE uuid IN (...)
      ORDER BY id FOR UPDATE` locks the payer and all payees.
   3. Checks on the locked rows: every firm exists, the payer can pay, no payee
      balance overflows.
   4. One multi-row `INSERT` into `payments`, then relative updates:
      `balance_cents = balance_cents - total` for the payer, `+ credit` for each
      payee in ascending id order.
   5. COMMIT, then 201.

### Why it is safe with several instances

* **No double spend.** The balance is checked only after `FOR UPDATE` has locked
  the payer's row. A second transaction for the same payer waits for the first
  one to finish and then reads the new balance. Two parallel L→N "300" requests
  with 500 dollars on L give one 201 and one 422 (`tests/concurrency/test_double_spend.py`).
* **No deadlocks by design.** Every transaction takes all its row locks in one
  statement, in ascending `id` order. A transaction waits for its first missing
  row while holding nothing that the other needs, so a cycle cannot form.
  Opposite (P→L with L→P) and cyclic (P→L, L→N, N→P) batches all finish with
  exactly one attempt each (`tests/concurrency/test_counter_transfers.py`).
* **Deadlocks anyway** (`40P01`, e.g. from a manual session) are retried: the
  transaction is rolled back, the connection goes back to the pool, after a
  50–100 ms pause the batch runs again and reads fresh balances. At most 4
  attempts (`DB_MAX_ATTEMPTS`, 1–4), then 503.
* **Lock and statement timeouts** are not retried: 503, so a stuck request does
  not hold a connection and a worker for long.
* **All or nothing.** Every write is inside the one transaction; a failure at
  any step rolls it all back. The database guards it as well:
  `CHECK (balance_cents >= 0)`, `CHECK (amount_cents > 0)`, foreign keys,
  `NOT NULL` everywhere.
* **Unknown COMMIT outcome.** If the connection breaks during COMMIT the service
  cannot know whether the batch was applied, and says so (500
  `commit_outcome_unknown`) rather than inviting a retry that could pay twice.
* **nginx** never re-sends a POST to the other instance once it has been sent
  (`proxy_next_upstream error timeout`, no `non_idempotent`). If an instance
  dies mid-request the client gets 502 or 504, and the batch is either fully
  applied or not at all (`tests/compose/test_instance_failure.py`).

### Observability

One JSON line per request on stdout (logger `app.requests`): status, error code,
payer UUID, number of payments, total in cents, time inside transactions,
number of attempts, request duration. The body and descriptions are never
logged, and the engine hides bound parameters in database error messages.

### Layout

```
app/
  main.py         create_app(): settings, engine, error handlers, request log
  api.py          the endpoint
  body.py         Content-Type, 1 MiB limit, strict JSON
  schemas.py      Pydantic models, UUID normalisation, validate_batch()
  money.py        amount string -> integer cents
  service.py      prepare_batch(), process_batch(): the transaction and retries
  db.py           engine, SQLSTATE -> domain errors
  errors.py       error classes and handlers
  request_log.py  per-request JSON log line
  tables.py       SQLAlchemy Core tables
  config.py       settings from environment variables
migrations/       Alembic (0001: firms, payments)
scripts/          seed.sql, reset.sql, apply_sql.py
examples/         the sample request from the task and sample.sh
docs/             task, specification, clarifications, architecture, plan, test cases
```

## Assumptions

Decisions made where the task leaves room (all of them are in
`docs/clarification.md` with the reasoning):

* **API.** The path is `POST /bulk_payments`. 201 has an empty body. Errors use
  `{"error": {"code", "message"}}`, plus `details` for field errors.
  No authentication. No `Retry-After`.
* **No idempotency.** The same request sent twice is applied twice if the payer
  can afford it. An optional `Idempotency-Key` is the first improvement below.
* **Amounts** are strings, positive, with at most two decimals, and fit in
  `INTEGER` cents (up to $21,474,836.47 per amount, per total and per balance).
* **Validation.** Unknown fields are rejected. `description` is required, may
  be empty, has at most 1000 characters and no NUL. A batch has 1 to 1000
  payments and a body of at most 1 MiB. Paying yourself is rejected. The same
  payee may appear several times. Overdraft is not allowed.
* **Schema** as in the task, with the constraints above, and `name` and
  `description` are `NOT NULL`. No extra tables or columns.
* **Transactions.** One transaction per attempt. Deadlocks are retried, up to
  4 attempts with a 50–100 ms pause. Lock timeout 2 s and statement timeout 5 s
  give 503 without a retry. Any error during COMMIT is reported as an unknown
  outcome.
* **Firms.** Any firm may pay and receive; there is no firm status.
* **Endpoints.** Only `POST /bulk_payments`; no read endpoints.
* **Running.** Docker Compose is required. `migrate` runs Alembic and the seed
  once before the instances start. The seed adds missing demo firms and never
  overwrites data; `make reset` is the explicit way back to the task's state.
* **Scope.** The core service, tests, and two instances behind nginx.

## Issues I ran into

* **Seed versus real data.** The first seed wiped the tables. That is fine for
  a demo but would destroy data on any rerun of `migrate`. Now the seed only
  adds missing firms and never moves the id sequence back, and wiping is a
  separate, explicit `make reset`.
* **Content-Type parsing** needed explicit rules: case-insensitive, an optional
  single `charset=utf-8` (also quoted), and 415 for unbalanced quotes or a
  repeated charset.
* **A test that passed by luck.** The opposite-transfers test first gave Lopez
  only $500 for 50 outgoing $100 payments. It passed only because the incoming
  payments happened to commit first. Lopez now starts with enough money, so the
  result no longer depends on the order of the transactions.
* **A mutation test hung.** When the retry pause was moved inside the
  transaction, a test's own concurrent `UPDATE` waited forever. The test now
  sets its own short `lock_timeout`, so it fails instead of hanging.
* **nginx sent 9 of 10 requests to one instance.** Each nginx worker kept its
  own round-robin position. A shared `zone` in the upstream fixed it: 5 and 5.
* **A killed instance may answer 504, not 502.** When a container dies, its
  connections can vanish without a reset, so nginx waits for
  `proxy_read_timeout` (30 s). The outcome of such a request is unknown, the
  same as for 502.
* **Error messages carried request data.** By default SQLAlchemy appends bound
  parameters (descriptions included) to database errors, which end up in
  logged tracebacks. The engine now uses `hide_parameters=True`.
* **Data did not survive `make down`.** The postgres image keeps its data in an
  anonymous volume, so every new container started empty. A named volume
  (`pgdata`) fixed it; `make clean` deletes it.

## Possible improvements

* **Idempotency.** An optional `Idempotency-Key` header with a
  `bulk_requests` table written in the same transaction. A repeated key returns
  the stored answer. This is also what would let a client retry safely after
  `commit_outcome_unknown`.
* **`BIGINT` money columns**, so batches over $21.4M are possible (they are
  rejected with 422 now).
* **Grouping and audit.** `payments.created_at` and a batch id, so it is
  possible to tell which payments came in one request.
* **Native `UUID` type** for `firms.uuid`: validated by the database, smaller
  index.
* **Authentication and authorisation:** who may pay from which firm.
* **Read endpoints** for balances and payment history (today `make sample`
  reads balances straight from the database).
* **`Retry-After`** on 503, metrics (requests, attempts, lock waits) and
  tracing.
* **Health endpoint** on the application. Today the compose health check only
  tests that the port accepts connections.

## Two quick questions

**How much time did you spend on this task?** _TODO (Alex)_

**How proud are you of your work?** _TODO (Alex)_
