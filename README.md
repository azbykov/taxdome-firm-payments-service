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
`make sample` again applies the batch again, because the sample request has no
`Idempotency-Key`. With one, the second run is a replay and changes nothing:

```bash
IDEMPOTENCY_KEY=sample-1 make sample
```

| Command | What it does |
|---|---|
| `make up` / `make down` | start / stop the system; the database volume is kept |
| `make clean` | stop the system and delete the database volume |
| `make logs` | follow the request logs of both instances |
| `make seed` | add missing demo firms, keep existing data |
| `make reset` | delete all firms, payments and idempotency keys, then seed the task's state |
| `make sample` | send `examples/sample_request.json`, print the balances (`IDEMPOTENCY_KEY=...` adds the header) |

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

`make test` runs about 650 unit, integration and concurrency tests against the
PostgreSQL from compose. Each test session creates its own throwaway database
(`payments_test_<random>`), migrates it with Alembic, and drops it at the end;
the `payments` database is not touched.

With the full system up (`make up`), `make test-compose` also runs tests through
nginx against both instances. **It resets the demo data in `payments`.**

| Folder | What it covers |
|---|---|
| `tests/unit` | amount parsing, schema validation, aggregation, error mapping, settings, `Idempotency-Key` format, request fingerprint |
| `tests/integration` | HTTP contract, transaction, rollback on a failed step, timeouts, deadlock retries, unknown COMMIT outcome, request log, `Idempotency-Key` (replay, conflict, no COMMIT on a replay), health checks (refused, hung connection, hung query, silent network) |
| `tests/concurrency` | real parallel transactions on two engines (two "instances"): double spend, opposite and cyclic transfers, random load, two requests racing on one key |
| `tests/compose` | through nginx: requests reach both instances, 100 parallel requests, one instance killed under load (also with keys and resends), PostgreSQL stopped and started (instances go unhealthy and back), `make sample` |

The guarantees that the database provides (locking, rollback) were also checked
by mutation: break the mechanism on purpose (drop `FOR UPDATE`, lock the payer
before the payees, commit after the debit, retry every error...) and see the
tests go red. None of those changes is committed.

### Continuous integration

GitHub Actions (`.github/workflows/ci.yml`) runs on every push and every pull
request, on `ubuntu-latest`, with the same `make` targets as above:

| Job | Steps |
|---|---|
| `test` | `make install`, `make db-up`, `make test` |
| `compose` | `make install`, `make up`, `make test-compose`, then `make reset` and `make sample` (201 and the task's balances) |

A failed job prints the container logs; both jobs end with `make clean`. A newer
push to the same branch cancels the run still in progress.

## The solution

### At a glance

![Client requests pass through nginx to two FastAPI instances, which share one PostgreSQL database](docs/diagrams/architecture.png)

The diagram is generated from the [editable D2 source](docs/diagrams/architecture.d2).
The instances keep no payment state in memory; PostgreSQL provides the shared
locks and atomic commit. See the [transaction flow diagram](docs/diagrams/README.md)
for the steps within one request.

How one batch is applied, on whichever instance gets it:

1. **Check the request** without the database: Content-Type, size, JSON,
   fields, amounts, total, no self payment.
2. **Begin a transaction and lock the firms.** One `SELECT ... FOR UPDATE`
   locks the payer and all payees in ascending `id` order. A concurrent batch
   for the same firms waits here, so two debits can never both see the old
   balance, and the fixed order rules out lock cycles.
3. **Check balances, write.** On the locked rows: firms exist, the payer can
   pay, no payee overflows. Then insert the payments and update the balances.
4. **`COMMIT` → `201`.** Any error before COMMIT rolls everything back. A
   deadlock (`40P01`) is retried up to three times (four attempts in all). If
   the connection breaks during COMMIT itself, the answer is 500
   `commit_outcome_unknown` (see below).

The rest of this section gives the details.

### API

```
POST /bulk_payments
Content-Type: application/json
Idempotency-Key: 8e03978e-40d5-43e8-bc93-6894a57f9324     (optional)

{
  "payer_firm_uuid": "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41",
  "payments": [
    {"amount": "6250", "payee_firm_uuid": "e5f18b3c-...", "description": "Overflow returns, August 2026"}
  ]
}
```

On success: `201 Created` with an empty body, sent only after COMMIT. A replay
of a request with the same `Idempotency-Key` gets the same answer plus
`Idempotent-Replayed: true` (see below).

### Health checks

Both are `GET`, reachable through nginx on 8080, and answered with
`Cache-Control: no-store`.

| Path | Answer | What it means |
|---|---|---|
| `/health/live` | `200 {"status": "ok"}` | the process answers HTTP; the database is not touched |
| `/health/ready` | `200 {"status": "ok", "checks": {"database": "ok"}}` or `503 {"status": "unavailable", "checks": {"database": "unavailable"}}` | PostgreSQL is reachable |

* **What ready checks.** It opens a new connection of its own, outside the
  request pool, and runs `SELECT 1`. A 200 means a new connection to PostgreSQL
  can be made and a query answered. It does **not** mean the request pool has
  a free connection: under load POST can answer 503 (pool exhausted) while
  ready says 200. The schema version is not checked either.
* **Bounded in time.** The whole check (connect and query) has a deadline,
  `HEALTH_TIMEOUT_MS` (2000 by default), so a hung connection, a slow query or
  a network that goes silent ends as 503 within about 2 s. Tests cover all
  three, including a proxy that lets the login through and then drops every
  byte.
* **Docker Compose** uses `/health/ready` as the healthcheck of `app1` and
  `app2` (every 2 s, unhealthy after 3 failures). Docker does not restart an
  unhealthy container; the status gates nginx's start and `make up`. nginx does
  not use it to pick an instance (open-source nginx has no active checks): with
  the database down both instances are unhealthy and still answer POST with
  503 `service_unavailable`.
* **Logs.** Successful health requests are not logged. A failed ready check
  writes the request line (503, `database_unavailable`) and a line from the
  `app.health` logger with the kind of failure (`timeout` or an error class
  such as `OperationalError`), never the host, port, user or database name.

### Errors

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
  504 because an instance died mid-request, or a client-side timeout. **Without
  an `Idempotency-Key`, do not resend such a batch blindly**: check the balances
  or the payments first, since a resend pays twice if the first one went
  through. **With a key, resend the same request with the same key**: if the
  batch was applied you get the replay, otherwise it is applied now.

The first check that fails decides the answer:

| Status | `code` | When | Changed? |
|---|---|---|---|
| 415 | `unsupported_media_type` | `Content-Type` is not `application/json`, optionally with `charset=utf-8` (case does not matter) | no |
| 400 | `invalid_idempotency_key` | `Idempotency-Key` is sent but empty, longer than 255 characters, has other characters than `A-Z a-z 0-9 - _ . : ~ + / =`, or is sent twice | no |
| 413 | `payload_too_large` | the body is over 1 MiB (counted while reading, not from `Content-Length`) | no |
| 400 | `invalid_json` | not valid UTF-8 JSON (`NaN`/`Infinity` included), or nested deeper than the parser allows | no |
| 422 | `validation_error` | wrong shape, unknown fields, 0 or more than 1000 payments, bad UUID, `description` over 1000 characters or with NUL, bad `amount` format, zero amount | no |
| 422 | `amount_out_of_range` | an amount, the batch total or a payee's new balance is over 2 147 483 647 cents | no |
| 422 | `self_payment` | the payer is also a payee | no |
| 422 | `unknown_firm` | the payer or a payee does not exist | no (rolled back) |
| 422 | `insufficient_funds` | the payer's balance does not cover the whole batch | no (rolled back) |
| 409 | `idempotency_key_reused` | the `Idempotency-Key` was already used for a different batch | no |
| 503 | `service_unavailable` | no free database connection within 2 s (`DB_POOL_TIMEOUT_MS`), lock wait over 2 s (also for a key held by a parallel request), statement over 5 s, deadlock still there after 4 attempts, or the database is unreachable before COMMIT | no (rolled back or never started) |
| 500 | `internal_error` | any other error before COMMIT; the traceback goes only to the log | no (rolled back) |
| 500 | `commit_outcome_unknown` | the connection failed during COMMIT | **unknown**: all or nothing |

`amount` is a string of ASCII digits with up to two decimals: `"300"`, `"5800.5"`,
`"0.5"` and `"1.50"` are fine; `".5"`, `"5."`, `"007"`, `"1e3"`, `"-5"`, `" 10"`
and JSON numbers are rejected. It is turned into integer cents without floats.
UUIDs must have dashes and are lower-cased before use.

### Idempotency-Key

The header is optional; without it nothing changes. With it, the client can
resend a request whose answer it lost and be sure the batch is applied once.

* **Format.** 1 to 255 characters from `A-Z a-z 0-9 - _ . : ~ + / =`, case
  matters; a UUID is a good choice. The quoted form of the IETF draft
  (`"abc"`) means the same key as `abc`.
* **Keys belong to the payer.** A key is unique per payer firm: two payers may
  use the same key independently, and neither gets a 409 or waits because of
  the other's key. There is no authentication, so the payer stands in for
  "the client".
* **Same key, same batch,** after the first one was committed: `201`, empty
  body, `Idempotent-Replayed: true`. Nothing is written and the balances are
  not checked again, so the replay works even if the payer could not afford
  the batch any more.
* **Same payer, same key, other batch:** `409 idempotency_key_reused`. Batches are
  compared after validation: the payer, then every payment in order as
  (payee, cents, description). `"300"` and `"300.00"` are the same, UUID case
  and JSON formatting do not matter; the order of payments and the exact
  descriptions do.
* **Only committed batches keep their key.** A rejected request (any 4xx, 503
  or 500 before COMMIT) rolls the key back with everything else, so the same
  key can be sent again and is checked afresh.
* **A parallel request of the same payer with the same key** waits until the first one ends: it
  replays after a COMMIT, or runs the batch itself after a ROLLBACK. If it
  waits longer than 2 s, it gets 503 and can resend.
* Keys are kept indefinitely (table `idempotency_keys`, primary key
  `(payer_firm_id, key)`, 32-byte SHA-256 of the batch per key).

The full design, with the SQL and every failure case, is in
[`docs/idempotency.md`](docs/idempotency.md).

### Request path

1. Content-Type, size, JSON, schema, amounts: all without the database.
2. Batch checks without the database: total within range, no self payment.
   Credits are summed per payee (a payee may appear more than once).
3. One transaction (`app/service.py`):
   1. `SET LOCAL lock_timeout = 2s`, `SET LOCAL statement_timeout = 5s`.
   1. With a key only: `INSERT INTO idempotency_keys (payer_firm_id, key, ...)
      ... ON CONFLICT (payer_firm_id, key) DO NOTHING`; the payer's id comes
      from a plain subquery on `firms`, which locks nothing. If the key is
      committed already, read its fingerprint, `ROLLBACK` (no COMMIT) and
      answer the replay or 409.
   2. **One** `SELECT id, uuid, balance_cents FROM firms WHERE uuid IN (...)
      ORDER BY id FOR UPDATE` locks the payer and all payees.
   3. Checks on the locked rows: every firm exists, the payer can pay, no payee
      balance overflows.
   4. One multi-row `INSERT` into `payments`, then relative updates:
      `balance_cents = balance_cents - total` for the payer, `+ credit` for each
      payee in ascending id order.
   5. COMMIT (the key row included), then 201.

### Why it is safe with several instances

* **No double spend.** The balance is checked only after `FOR UPDATE` has locked
  the payer's row. A second transaction for the same payer waits for the first
  one to finish and then reads the new balance. Two parallel L→N "300" requests
  with 500 dollars on L give one 201 and one 422 (`tests/concurrency/test_double_spend.py`).
  The test holds the first transaction after its check and releases it only
  when PostgreSQL reports the second one blocked by it (`pg_blocking_pids`);
  without `FOR UPDATE` nothing is blocked and the test fails.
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
  `CHECK (balance_cents >= 0)`, `CHECK (amount_cents > 0)`,
  `payments_payer_payee_check` (`payer_firm_id <> payee_firm_id`, behind the
  `self_payment` check), foreign keys, `NOT NULL` everywhere.
* **Unknown COMMIT outcome.** If the connection breaks during COMMIT the service
  cannot know whether the batch was applied, and says so (500
  `commit_outcome_unknown`) rather than inviting a retry that could pay twice.
* **One batch per key across instances.** The key row is inserted first, before
  the firm rows are locked, and committed with the payments. Another
  transaction inserting the same key waits on the unique index until the
  first one ends; PostgreSQL then tells it whether the first committed (it
  replays) or rolled back (it runs the batch). A waiting transaction holds no
  locks, so this adds no deadlock. `idempotency_keys.payer_firm_id` has **no
  foreign key** on purpose: the check would take `FOR KEY SHARE` on the payer's
  row before the batch's `FOR UPDATE`, and two keyed batches of one payer would
  deadlock. A test runs 40 such batches at once and requires one attempt each;
  with the foreign key it fails. A test holds the first transaction right
  after its key INSERT and releases it only when PostgreSQL shows the second
  one waiting for it (`tests/concurrency/test_idempotency_race.py`).
* **nginx** never re-sends a POST to the other instance once it has been sent
  (`proxy_next_upstream error timeout`, no `non_idempotent`). If an instance
  dies mid-request the client gets 502 or 504, and the batch is either fully
  applied or not at all (`tests/compose/test_instance_failure.py`).

### Observability

One JSON line per request on stdout (logger `app.requests`): status, error code,
payer UUID, number of payments, total in cents, time inside transactions,
number of attempts, request duration, and the `Idempotency-Key` outcome
(`none`, `new`, `replayed`, `conflict`). The body, descriptions and the key
itself are never logged, and the engine hides bound parameters in database
error messages. Successful health checks are not logged; failed ones are (see
"Health checks").

### Layout

```
app/
  main.py         create_app(): settings, engine, error handlers, request log
  api.py          the endpoint
  health.py       GET /health/live, GET /health/ready
  body.py         Content-Type, Idempotency-Key, 1 MiB limit, strict JSON
  idempotency.py  Idempotency-Key format, batch fingerprint
  schemas.py      Pydantic models, UUID normalisation, validate_batch()
  money.py        amount string -> integer cents
  service.py      prepare_batch(), process_batch(): the transaction and retries
  db.py           engine, SQLSTATE -> domain errors
  errors.py       error classes and handlers
  request_log.py  per-request JSON log line
  tables.py       SQLAlchemy Core tables
  config.py       settings from environment variables
migrations/       Alembic (0001: firms, payments; 0002: idempotency_keys;
                  0003: keys per payer, no payment to self)
scripts/          seed.sql, reset.sql, apply_sql.py, init-test-db.sql
examples/         the sample request from the task and sample.sh
docs/             task, specification, clarifications, architecture, plan, test cases, idempotency
```

## Assumptions

Decisions made where the task leaves room (all of them are in
`docs/clarification.md` with the reasoning):

* **API.** The path is `POST /bulk_payments`. 201 has an empty body. Errors use
  `{"error": {"code", "message"}}`, plus `details` for field errors.
  No authentication. No `Retry-After`.
* **Idempotency is optional.** Without an `Idempotency-Key` the same request
  sent twice is applied twice if the payer can afford it. With one, see
  "Idempotency-Key" above: 409 for a reused key, replays marked with
  `Idempotent-Replayed: true`, keys unique per payer and kept indefinitely,
  rejected requests not remembered.
* **Amounts** are strings, positive, with at most two decimals, and fit in
  `INTEGER` cents (up to $21,474,836.47 per amount, per total and per balance).
* **Validation.** Unknown fields are rejected. `description` is required, may
  be empty, has at most 1000 characters and no NUL. A batch has 1 to 1000
  payments and a body of at most 1 MiB. Paying yourself is rejected. The same
  payee may appear several times. Overdraft is not allowed.
* **Schema** as in the task, with the constraints above, and `name` and
  `description` are `NOT NULL`, and a payment to self is refused by a CHECK.
  The only extra table is `idempotency_keys`.
* **Transactions.** One transaction per attempt. Deadlocks are retried, up to
  4 attempts with a 50–100 ms pause. Lock timeout 2 s and statement timeout 5 s
  give 503 without a retry. Any error during COMMIT is reported as an unknown
  outcome.
* **Firms.** Any firm may pay and receive; there is no firm status.
* **Endpoints.** `POST /bulk_payments`, plus `GET /health/live` and
  `GET /health/ready` for the compose healthchecks. No endpoints to read
  balances or payments.
* **Beyond the task.** Not asked for in the PDF, added as improvements: the
  optional `Idempotency-Key`, the health checks, the per-request JSON log and
  CI.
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
* **`engine.begin()` commits on a normal exit.** The replay branch of an
  `Idempotency-Key` must end without COMMIT, but returning from inside
  `engine.begin()` commits. The transaction is now opened explicitly and the
  replay ends with an explicit `ROLLBACK`; a test checks the statements sent to
  the database.
* **Testing a race without sleeps.** The first idea for the two-requests-one-key
  test was a 50 ms pause. It is replaced by a barrier: the first transaction
  stops after its key INSERT and is released only when `pg_stat_activity`
  shows the second one waiting on it. The double-spend test works the same way.
* **Keys were global at first.** A key used by one payer gave another payer a
  409, so keys became per payer. Migration `0003` changes the primary key to
  `(payer_firm_id, key)` and deletes the keys stored before it: they cannot be
  given a payer, since only a hash of the batch is kept. That is acceptable here
  because the database holds demo data only. On a live system a resend with an
  old key would then apply its batch again, so the old keys would have to be
  kept and checked until they expire.
* **Load tests that failed for the wrong reason.** With hundreds of parallel
  requests and 15 pooled connections per instance, a request on a busy machine
  could wait more than the 2 s pool timeout and get 503. The load and lock-order
  tests now run at most as many requests per instance as its pool holds (they
  still catch an inconsistent lock order); running out of pooled connections has
  its own test (503, nothing written). Through nginx, TC-141 keeps 20 requests in
  flight. Under heavy CPU load a queue of transactions on one row could still
  wait longer than the 2 s `lock_timeout` (503 `LockTimeout`, caught once in 17
  loaded runs); the contention tests therefore use a 10 s lock timeout, and the
  2 s timeout keeps its own test (TC-148). A failed contention test names the
  exception behind each 503. Compose tests check that both instances got traffic, not an exact 5/5
  split.

## Possible improvements

* **Idempotency keys:** a retention period with a cleanup job (the table now
  grows forever), and keys bound to an authenticated client once there is
  authentication.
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

## How I worked

**Tool:** [Claude Code](https://claude.com/claude-code) (Anthropic), in the
Claude desktop app, as a pair programmer, with the Claude Opus 5.5 model
(`claude-opus-5-5`, as recorded in the logs). No other AI tools were used.

* **Before code.** The task was turned into a specification, a list of
  clarifying questions with the decision on each one, an architecture note, a
  test-case list and a task-by-task plan (`docs/`). Every decision there was
  mine; Claude drafted, asked and checked consistency.
* **Implementation, one task at a time** (T01–T22 in `docs/plan.md`, then the
  `Idempotency-Key` work I-00–I-11 in `docs/idempotency.md`). For each task
  Claude wrote the first test from the plan and showed it failing, then the
  code, ran the whole suite against PostgreSQL and stopped. I reviewed the
  result, asked for changes where I disagreed (the seed must not wipe data,
  the Content-Type rules, the Lopez balance in TC-143, the pool timeout, the
  wording about unknown outcomes, the database volume) and only then approved
  the commit. Pushing to GitHub I did myself.
* **Checks Claude ran beyond the tests:** mutation runs for the guarantees the
  database gives (each change reverted, none committed), three runs in a row of
  the concurrency tests, and a run of this README from a clean clone.

The history is not squashed: one commit per task, in the order the work was
done (`git log --oneline`).

**Raw logs:** `docs/ai-logs/` holds the Claude Code session exports as they
were written, without edits.

## Two quick questions

**How much time did you spend on this task?** More than 6h: about 8 hours,
including breaks.

**How proud are you of your work?** Very proud.
