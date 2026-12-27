# Verification report

Local verification results and reproducible commands are recorded here before submission.

- Integration suite: 19 tests passed, including the real HTTP SSE/reconnect test.
- Race test: 100 riders, 300 orders, 8 competing dispatcher threads, duplicate concurrent accepts.
- Invariants checked: one accepted offer per order; persisted rider load equals active orders; reservations equal pending offers; load plus reservations never exceeds capacity.
- Other coverage: idempotency races, state transitions, payment signatures/replays, cross-account access, stale locations, offer expiry, cancellation races, worker restart, support tool calling and provider fallback.
- `ruff check app scripts tests`: passed.
- Live HTTP simulator: **300/300 orders assigned and delivered, 100 moving riders, zero reported errors**, completed in **22.85 seconds** on this local machine.
- Measured READY-to-accept latency: median **0.841 s**, p95 **5.722 s**. The run intentionally exhausts 200 carrying slots before the remaining 100 can be assigned; these measurements include capacity waiting and client polling.
- Raw report: [simulation-300.json](simulation-300.json).

Commands:

```sh
uv sync --frozen
uv run ruff check app scripts tests
uv run ruff format --check app scripts tests
uv run pytest -q
uv run python scripts/simulate.py --orders 300 --riders 100 --duration 120 --output docs/simulation-300.json
```

These are local results, not a production availability or throughput guarantee. Docker and the deployed Render service require their own verification. TestClient emits an upstream Starlette/httpx deprecation warning with the locked versions; it does not affect the tests.

## PostgreSQL migration verification

All 19 original tests passed after the migration. The additional opt-in Neon PostgreSQL test passed in 61.77 seconds from the local machine: concurrent idempotency, signed payment replay, GiST candidate search, reservation capacity, concurrent duplicate accepts, location/ETA, cancellation release, and persistence across a fresh application pool. The earlier 300-order benchmark was local SQLite, not a Neon or Render throughput claim.
