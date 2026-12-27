# Tomato Live

A backend for paid food orders, asynchronous nearest-rider dispatch, capacity-safe offers, and live delivery tracking. FastAPI serves the API and SSE gateway; a background worker consumes a durable SQL queue. The free deployment uses Neon PostgreSQL with a GiST spatial index; SQLite WAL/R*Tree remains available for local development.

**Live API:** https://tomato-live-gbtn.onrender.com · **API docs:** https://tomato-live-gbtn.onrender.com/docs · **OpenAPI:** `/openapi.json` · **Health:** `/health`

This repository includes the implementation, concurrency tests, a live HTTP simulator, Docker configuration, and a Render Blueprint. Source: https://github.com/anish03-hub/tomato-live. A public live URL is added only after deployment is verified.

## Run locally

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).

```sh
uv sync --frozen
cp .env.example .env
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
# Put the generated value in .env as JWT_SECRET, replacing the placeholder.
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/docs`. `ENABLE_EVAL=true` enables the required evaluator actor hook. `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test` is deliberately the public mock-provider test secret, never a real payment credential.

Alternatively, after configuring `.env`:

```sh
docker compose up --build
```

For local SQLite mode, the named Docker volume persists the database across restarts. For deployment, set `DATABASE_URL` to your Neon connection URL; all state then lives in PostgreSQL. Keep a stable JWT secret across restarts. Development without an explicit secret generates an ephemeral secret; production refuses to start without both a configured JWT secret and PostgreSQL `DATABASE_URL`. All dependencies are locked in `uv.lock`.

## Test logins and evaluator bootstrap

No fixed passwords or real user accounts are committed. Generate test actors:

```sh
curl -sS http://127.0.0.1:8000/api/eval/actors \
  -H 'Content-Type: application/json' \
  -d '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":12.9716,"lng":77.5946},"rider_capacity":2}'
```

The response is exactly the required top-level structure:

```json
{
  "riders": [{"id": "…", "token": "…", "capacity": 2}],
  "restaurants": [{"id": "…", "token": "…"}],
  "customers": [{"id": "…", "token": "…"}]
}
```

Use each actor's token as `Authorization: Bearer <token>`, or paste it into **Authorize** in `/docs`. Tokens expire after 24 hours; run the hook again for new test identities. Riders are initially online near the supplied center, then must ping at least every 60 seconds. The hook creates at most 500 riders, 500 restaurants, and 1,000 customers per request.

Normal customers can `POST /api/auth/register` and `POST /api/auth/login` with `{"email":"you@example.com","password":"at-least-ten-characters"}`. Registration always creates a customer. To bootstrap an administrator, set `ADMIN_EMAIL` and an `ADMIN_PASSWORD` of at least 12 characters before the first start, then log in normally. An admin can provision restaurant/rider tokens through `POST /api/admin/actors`. The bootstrap does not silently rotate existing credentials.

The eval endpoint is disabled by default. The evaluation Render configuration enables it; optional `EVAL_API_KEY` requires `X-Eval-Key` if set. Leave it empty for the automated harness, which does not supply that header. Do not use real customer data in this public evaluation deployment.

## API contract

All errors use:

```json
{"error":{"code":"illegal_transition","message":"Cannot change PLACED to READY","details":null,"request_id":"…"}}
```

Validation errors include field names without echoing passwords or full inputs. `401` means missing/invalid authentication, `403` ownership/role denial, `404` missing resource, `409` state conflict, `422` invalid input, `429` rate limit, and `503` a temporary database failure. Requests over 64 KiB are rejected with `413`.

| Endpoint | Actor | Contract |
|---|---|---|
| `POST /api/orders` | Customer | Requires `Idempotency-Key`; returns `201`, or `200` on retry |
| `POST /api/orders/:id/status` | Owning restaurant, assigned rider, customer cancellation, or admin | `{"status":"READY"}` etc. |
| `POST /api/riders/:id/location` | That rider or admin | `{"lat":12.97,"lng":77.59,"recorded_at":1798214400.0}`; timestamp optional |
| `GET /api/riders/:id/offers` | That rider or admin | `{"offers":[{"offer_id":"…","order_id":"…","expires_at":1798214430.0}]}` |
| `POST /api/riders/:id/offers/:offerId/accept` | That rider or admin | Empty body; returns the assigned order |
| `GET /api/orders/:id` | Owner customer, owner restaurant, assigned rider, or admin | Order, location, payment flag, ETA |
| `GET /api/orders/:id/track` | Same access as order read | Authenticated SSE |
| `POST /api/payments/webhook` | Signed provider | Raw-body HMAC contract below |
| `POST /api/support/ask` | Actor authorized for the order | `{"order_id":"…","question":"Why is it late?"}` |
| `GET /api/admin/delays` | Admin | Evidence-based delay categories, oldest 500 open orders |
| `GET /api/admin/metrics` | Admin | Queue depth/lag, online riders, worker health |

Create-order example (using the returned restaurant ID and customer token):

```sh
curl -sS http://127.0.0.1:8000/api/orders \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  -H 'Idempotency-Key: checkout-001' -H 'Content-Type: application/json' \
  -d '{"restaurant_id":"REPLACE_WITH_RESTAURANT_ID","items":[{"name":"Tomato bowl","quantity":2,"unit_price":12000}],"delivery_location":{"lat":12.98,"lng":77.60}}'
```

Money is always **integer minor units** (e.g. paise), never floating-point currency. `total` is calculated from the submitted mock-menu items. An optional `total` must equal the item sum. A production menu/pricing catalog is outside this mock backend; client-supplied prices would need server-side catalog lookup before taking real payments.

Idempotency keys are scoped to the authenticated customer and stored transactionally. The same normalized request and key returns the same order ID with its current representation and `Idempotency-Replayed: true`. A different request with that key returns `409`. Keys are not evicted during the evaluation period.

## Lifecycle and dispatch

```text
PLACED ── payment confirmed + restaurant acceptance ──> ACCEPTED
       ── restaurant preparation ──> READY
       ── assigned rider pickup ──> PICKED_UP ──> DELIVERED
```

Payment confirmation sets `paid=true`; it does **not** automatically represent restaurant acceptance. The restaurant must then post `ACCEPTED`. Customers may cancel `PLACED` or `ACCEPTED`; restaurants/admins may also cancel `READY`. No one may cancel after pickup. Repeating a permitted transition to the current state is idempotent. Mock cancellation releases capacity but does not implement a real refund provider.

`READY` commits the status and a dispatch job in one transaction. HTTP never searches for or offers a rider. While deliveries are active, the worker polls every 250 ms, selects the nearest fresh rider within 5 km, reserves a capacity slot, and issues a 30-second offer. No available rider means a retry after one second. With no dispatch jobs or assigned deliveries, the worker pauses for up to 10 minutes; successful POST requests wake it immediately. Render must run one API process for these local wakeups. A rejected-by-timeout rider is excluded from that order for 90 seconds from offer creation so other riders get a turn; afterward, they may be offered it again.

Accepting an offer atomically consumes its reservation, assigns the order, and increments active load. Expired offers return `409`, including when the expiry sweeper has not run yet. Repeating an already successful acceptance returns the same assignment. Cancellation and delivery free slots exactly once. A rider can carry two orders when capacity is two; route optimization is not implemented.

## Payments

The required webhook body is:

```json
{"id":"evt_unique","type":"payment.succeeded","data":{"order_id":"ORDER_ID","amount":24000}}
```

Sign the exact transmitted bytes, not a parsed/reserialized body:

```python
import hashlib, hmac, json, time, urllib.request

body = json.dumps({"id": "evt_unique", "type": "payment.succeeded",
                   "data": {"order_id": "ORDER_ID", "amount": 24000}}).encode()
t = str(int(time.time()))
digest = hmac.new(b"whsec_aiopen_r2_test", t.encode() + b"." + body, hashlib.sha256).hexdigest()
req = urllib.request.Request("http://127.0.0.1:8000/api/payments/webhook", data=body,
    headers={"Content-Type": "application/json", "X-Signature": f"t={t},v1={digest}"})
print(urllib.request.urlopen(req).read().decode())
```

Signatures outside a ±300-second window are rejected. Invalid signatures, incorrect amounts, conflicting reuse of an event ID, and payments against cancelled orders are rejected. An identical valid provider retry returns `200 {"received":true,"duplicate":true}` **without applying payment again**. Thus replayed side effects are rejected while ordinary delivery retries are safely acknowledged. Event IDs and paid-state updates commit atomically. A second valid event ID for an already-paid order is recorded but does not emit or apply payment again.

## Live tracking and ETA

```sh
curl -N "http://127.0.0.1:8000/api/orders/$ORDER_ID/track" \
  -H "Authorization: Bearer $CUSTOMER_TOKEN"
```

Each event uses `id`, `event`, and JSON `data` fields. Types are `snapshot`, `payment`, `status`, `assignment`, `location`, and `rider_offline`. A first connection gets a consistent snapshot and then changes; writes and event records share a transaction. Reconnect with `Last-Event-ID: <id>` to replay retained events. Missing/expired history resets to the current snapshot. Heartbeat comments are sent every 15 seconds. Connections close after one hour or token expiration; reconnect with valid credentials. The gateway polls the indexed event log every 500 ms and keeps no database transaction open while waiting.

Use `fetch()` streaming in browser clients to send the Bearer header; native `EventSource` cannot set arbitrary authorization headers. Tokens are never put into query strings. Cross-origin browser access is not enabled by default; configure an explicit allowed origin when adding a separate frontend.

Locations are stored as one current row per rider. PostgreSQL maintains a generated `POINT` column with a GiST index; local SQLite uses an R*Tree maintained by triggers. Out-of-order client timestamps are ignored and cannot keep a rider online. A server-received ping updates `last_seen`; silence for 60 seconds excludes a rider from dispatch and invalidates pending offers. Already-picked-up orders keep their rider, since silence does not prove the food can safely be reassigned.

ETA uses current rider distance to pickup plus delivery (or direct distance to delivery after pickup), a 1.3 road factor, 18 km/h average speed, and handling/extra-stop allowance. It updates on each location ping. Offline riders and orders without assignments have `eta_seconds: null`; completed deliveries have `0`. It is an estimate, not a traffic-aware routing promise. `promised_at` is a 45-minute target from order creation.

## AI support and ops delay reasons

Tools retain these names: **`get_order_tracking`**, **`classify_order_delay`**.

With `OPENAI_API_KEY` set, the service uses the OpenAI Chat Completions tool protocol in two rounds. It authorizes the order first, requires a tracking call, then requires delay classification. Every tool argument is checked against the bound order ID. Tool results come from real stored state. The response includes tool-call traces, status, ETA, evidence, delay reason, and `mode: "llm_tools"`. A deterministic renderer turns the verified facts into the answer; model-generated prose cannot overwrite them.

Without a key, `mode` is `deterministic_tools`. Provider failure or invalid calls uses `deterministic_fallback`. These are explicitly labelled fallbacks, **not a claim that a live model was used**. The LLM integration is tested with a mocked provider; an actual provider call must be verified with your key before claiming live AI functionality. Order coordinates and the question are sent to OpenAI in model mode; this demo uses synthetic actors/data.

Ops reasons include payment pending, restaurant acceptance/preparation, dispatch pending, pickup pending, rider offline, in transit, and overdue with unknown cause. The system never claims traffic, weather, or a restaurant incident without evidence.

## Test and simulate

```sh
uv run ruff check app scripts tests
uv run ruff format --check app scripts tests
uv run pytest -q
# Optional: real PostgreSQL tests against an isolated project, with DATABASE_URL configured
RUN_POSTGRES_TESTS=true uv run pytest -q tests/test_postgres.py

# Start the API first with ENABLE_EVAL=true, then:
uv run python scripts/simulate.py
uv run python scripts/simulate.py --orders 300 --riders 100 --duration 120
```

The simulator defaults to 200 orders and 100 moving riders with five-second pings. It signs payments, progresses restaurant statuses, accepts offers, simulates deliveries, checks persisted rider assignments, and writes a JSON report. Run on an isolated test deployment/database so old online simulated riders do not receive unhandled offers. The race test verifies capacity directly against the database as well as checking assignment uniqueness.

See [test evidence](docs/TEST_REPORT.md) and [architecture / interview walkthrough](ARCHITECTURE.md).

## Feature status

| Requirement | Implementation / limitation |
|---|---|
| M1 | JWT roles, ownership checks, validation, password hashing, consistent errors |
| M2 | Legal transitions, payment gate, transactional idempotency and cancellation |
| M3 | Indexed current-location writes; GiST (Postgres) / R*Tree (SQLite) bounded search plus Haversine distance; 60-second offline cutoff |
| M4 | Durable async queue, nearest rider, 30-second offers, transactional slot reservations |
| M5 | Authenticated SSE, durable replay, updated ETA, offline notification |
| M6 | Raw-body HMAC, timestamp bound, durable event deduplication, exact amount check |
| M7 | Two real-data tools, optional OpenAI tool calls, explicit deterministic fallback, ops classification |
| G1 | Parallel dispatch/acceptance, cancellation, expiry, and idempotency tests |
| G2 | Real HTTP 200-order/100-rider simulator; configurable 300-order run |
| Bonus | Multi-order capacity and auth/eval/support rate limits; no route optimization or surge assignment |

## Deploy to Render

See [DEPLOYMENT.md](DEPLOYMENT.md). The included `render.yaml` defines one **Render Free** Docker service in Singapore, with **no paid disk**, and uses a **Neon Free** PostgreSQL database through the secret `DATABASE_URL`. Do not paste database credentials into source files or commit them.

Render Free sleeps after 15 minutes without inbound traffic. During sleep the worker is stopped, and the next request has a cold start. Persisted orders and jobs survive because they are in Neon. Neon also has free compute/storage/transfer quotas. This deployment is suitable for a zero-cost demonstration but does **not** guarantee uninterrupted dispatch or immediate responses through 31 January. See [Render Free limitations](https://render.com/docs/free) and [Neon Free quotas](https://neon.com/docs/introduction/plans).

`/health` reports process/worker liveness using the latest worker result; idle health checks do not repeatedly query Neon. Authenticated API requests still verify the database connection. CI includes an isolated PostgreSQL service as well as local SQLite and real HTTP/SSE tests.

## AI usage log

This project was developed with OpenAI Codex assistance from the supplied brief: architecture, implementation, tests, simulator, and documentation were AI-assisted. Automated tests and live local checks are recorded in `docs/TEST_REPORT.md`. The support provider integration has mocked tests; live provider verification requires a configured key. Review the code and walkthrough before an interview. No claim is made that the submitter independently wrote every line; make any required authorship declaration truthfully under the organizer's rules.

Actor identity/role lookups are cached for up to 10 seconds per process to reduce repeated database reads. JWT signature and expiration are still checked on every request.
