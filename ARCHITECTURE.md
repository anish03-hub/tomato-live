# Tomato Live architecture

## Deployment and request flow

```mermaid
flowchart LR
    C[Customer / Restaurant / Rider] --> A[FastAPI HTTP API]
    P[Mock payment provider] --> H[Raw-body signature verifier]
    H --> A
    A --> D[(SQLite WAL: actors, orders, offers)]
    A --> Q[(Durable dispatch_jobs queue)]
    Q --> W[Async dispatch worker]
    W --> G[(Rider R*Tree spatial index)]
    W --> D
    D --> E[(Transactional order event log)]
    E --> S[SSE gateway]
    S --> C
    A --> T[Authorized support tools]
    T --> D
    L[Optional OpenAI tool orchestrator] <--> T
```

One ASGI process runs clear HTTP, worker, payment, tracking, and support modules. The worker is an independent asyncio task; all synchronous database operations run on worker threads. The HTTP `READY` path only records a job. No dispatch search runs inside an HTTP handler.

## Data model

| Table | Purpose and constraints |
|---|---|
| `actors` | UUID identity, customer/restaurant/rider/admin role, optional unique email and password hash; restaurant coordinates |
| `riders` | Stable numeric spatial key, actor FK, capacity, active load, reserved slots, current coordinates, server freshness, last client timestamp |
| `rider_geo` | SQLite R*Tree index over rider coordinates, maintained transactionally by insert/update triggers |
| `orders` | Owner, restaurant, items, integer total, pickup/dropoff, legal status enum, payment flag, assigned rider FK, timestamps/target |
| `idempotency` | Unique `(customer_id,key)`, canonical request hash and order FK |
| `dispatch_jobs` | One durable work item per order; due time and attempts; indexed due queue |
| `offers` | Order/rider pair, creation/expiry, state; unique partial indexes for one pending and one accepted offer per order |
| `payment_events` | Unique provider ID, exact body digest, order ID, received time |
| `events` | Monotonic cursor, order FK, event type and immutable snapshot; indexed by `(order_id,id)` |
| `rate_limits` | Shared fixed-minute counters for login, signup, eval, and support |

Foreign keys, status checks, offer uniqueness, and `CHECK(load >= 0 AND reserved >= 0 AND load + reserved <= capacity)` backstop application invariants. Schema version 1 is initialized idempotently; future changes need explicit migrations rather than editing live `CREATE TABLE` definitions.

## Why double assignment cannot happen

Every state-changing operation acquires `BEGIN IMMEDIATE` on the same SQLite database. SQLite serializes writers across threads and processes. WAL permits readers while a writer holds its transaction. Offer creation checks readiness, assignment absence, existing pending offers, location freshness, and capacity under this lock.

The transaction increments a rider's `reserved`, creates one pending offer, and reschedules the queue entry to the expiry time. Reservations consume capacity immediately: a capacity-two rider can have two offers, two active deliveries, or one of each. An outstanding offer cannot promise the same slot to another order.

Acceptance takes the same write lock, reads the clock **after** acquiring it, validates ownership/deadline/readiness/freshness, decrements `reserved`, increments `load`, marks the offer accepted, sets `orders.rider_id`, deletes the queue entry, and writes the assignment event. Either every change commits or none does. A duplicate successful acceptance returns the original assignment without touching counters. An accepted order has a single rider FK and a unique accepted offer.

The database constraint is the final capacity guard, even if a future code path makes a mistake. The tests reconcile counters against actual order and offer rows; they do not only trust the counters.

## Late accepts, failures, and recovery

- **Rider accepts after 30 seconds:** acceptance checks the deadline directly. It expires the pending offer, frees its reservation, makes the durable job due, commits, and returns `409`. It does not depend on the sweeper having run. A later accept of that same offer cannot revive it.
- **Expiry and acceptance race:** the first committed transaction decides the outcome. Acceptance at or after the deadline fails; an acceptance committed before expiry cannot later be expired because it is no longer pending.
- **Cancellation and acceptance race:** both serialize. If cancellation wins, the offer is cancelled. If acceptance wins, cancellation releases the assigned slot. Terminal-state retries cannot release capacity twice.
- **Crash after READY:** the job exists in the same commit as the status, so the worker finds it after restart.
- **Crash while issuing/accepting an offer:** uncommitted work rolls back; committed work contains all related state and events. No in-memory queue recovery is needed.
- **No available rider:** retry in one second with no offer held. Previously timed-out riders are temporarily excluded, then become eligible again.
- **Rider goes offline before acceptance:** outstanding offers expire and the next worker tick retries elsewhere. Freshness is also checked at acceptance.
- **Rider goes offline after pickup:** do not automatically hand the food to a second rider. Publish stale location, remove ETA, and classify `RIDER_OFFLINE` for ops.
- **Payment arrives twice:** unique event IDs and one transaction make the second delivery a no-op. Valid duplicate delivery gets HTTP 200; payload conflicts and stale signatures fail.
- **SSE process restarts:** clients reconnect with their last cursor and replay the durable event log. Events older than six hours are pruned; old cursors reset to a fresh snapshot.

## Spatial queries and location scaling

Each ping overwrites one small rider row rather than appending an unlimited GPS history. A trigger updates the R*Tree index in the same transaction. Nearest-rider search intersects a latitude/longitude bounding box, filters stale/full riders, computes exact Haversine distances over candidates, and chooses the nearest within the configured radius. Longitude searches split at the dateline. Near the poles the longitude window widens conservatively.

At 100 riders pinging every five seconds, ingestion is about 20 updates/second, plus at most `capacity` event writes per active rider. The existing benchmark exercises the evaluation-sized workload; it does not establish a sustained 50,000-order/day SLA. A single SQLite writer and per-subscriber event polling are explicit limits. Dense rider clusters also increase the candidates sorted per dispatch. Worker transactions process at most 50 due jobs per tick to bound write-lock time.

Six-hour event retention is cleaned in batches every minute. A city-scale deployment would need larger storage, event compaction/partitioning and bounded administrative queries. SQLite file pages are reused after deletion but files do not automatically shrink. Monitor disk use and back up with the SQLite backup API; copying just the main `.db` file while WAL is active can lose committed writes.

## ETA and support grounding

ETA follows a documented distance/speed model with pickup/delivery handling and an extra-stop allowance. It never fabricates a location when a rider is missing or stale. Traffic and road-routing APIs are deliberately not claimed.

The support API first enforces order ownership, then binds both permitted tools to one order. The optional LLM receives only that bound identity and may request `get_order_tracking` and `classify_order_delay`; arbitrary IDs or tools are rejected. Both responses are derived from a coherent database snapshot. The final wording is rendered from these verified facts. An LLM cannot invent a new status in the response. Delay categories distinguish observed blockers from unknown causes.

## Security and operations

- HS256 JWTs pin issuer, audience and algorithm, require expiration, and confirm the current database role. Public registration cannot choose an elevated role.
- Passwords use salted PBKDF2-HMAC-SHA256 with 600,000 iterations. Invalid and unknown account logins perform the same hashing work.
- Money uses validated integers. Payment verification signs exact raw bytes with constant-time digest comparison and a bounded timestamp window.
- Tokens are sent in headers, never tracking URLs. Coordinates are only visible to order participants/admins. No request-body/authorization logging.
- Login/signup/eval are rate-limited per direct client IP; support is limited per actor. A trusted proxy must be configured explicitly before using forwarded IP headers. This is not a distributed anti-abuse system.
- `/health` reports database connectivity and worker freshness. `/api/admin/metrics` exposes dispatch queue lag and online-rider count.
- Deploy one replica on one persistent local disk. Do not point independent replicas at copied databases or a network filesystem and assume these transaction guarantees still apply.
- No real refunds, menu catalog, route optimization, external push notifications, or high availability are implemented. The mock evaluation secret and public eval actors are evaluation-only facilities.

## Trade-offs and a growth path

Choosing SQLite/R*Tree and a durable SQL queue avoids a Redis-versus-SQL distributed transaction problem and makes evaluation reproducible with one service. It trades away horizontal writes and independent queue infrastructure. Reader polling is easy to replay after restart but is less efficient than pub/sub for thousands of simultaneous subscribers.

For sustained city-scale operation, migrate authoritative order/capacity/offer transactions to Postgres, use PostGIS or Redis GEO for candidate discovery, and retain authoritative capacity checks in SQL. Use row locks and a transactional outbox to publish durable queue and tracking updates to a broker. Location caches may be eventually consistent; assignment and capacity must stay transactional. Partition events and measure load on the actual hosting tier before selecting a throughput target.

## Walkthrough map

1. `app/orders.py`: state transitions, idempotency and atomic job enqueue.
2. `app/dispatch.py`: reservation, expiration, fresh nearest-rider search and acceptance boundary.
3. `app/db.py`: partial unique indexes and capacity check.
4. `app/tracking.py` / `app/main.py`: transactional snapshots, SSE replay and ETA.
5. `app/payments.py`: signature, timestamp, amount, event deduplication.
6. `app/support.py`: bound tool execution, delay evidence and fallback mode.
7. `tests/test_races.py`: 100 riders / 300 orders and invariant reconciliation.
