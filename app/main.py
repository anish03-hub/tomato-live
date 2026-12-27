import asyncio
import hmac
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException

from app import auth, dispatch, orders, payments, support, tracking
from app.config import Settings
from app.db import DATABASE_ERRORS, Database
from app.errors import APIError
from app.models import (
    CreateOrder,
    Credentials,
    ErrorView,
    EvalActors,
    Location,
    OffersView,
    OrderView,
    ProvisionActor,
    StatusUpdate,
    SupportQuestion,
)

logger = logging.getLogger(__name__)


def rate_limit(db, key, limit):
    window = int(time.time() // 60)
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO rate_limits VALUES(?,?,1) ON CONFLICT(key) DO UPDATE SET
                     count=CASE WHEN rate_limits."window"=excluded."window" THEN rate_limits.count+1 ELSE 1 END,
                     "window"=excluded."window" """,
            (key, window),
        )
        count = conn.execute("SELECT count FROM rate_limits WHERE key=?", (key,)).fetchone()[0]
    if count > limit:
        raise APIError(429, "rate_limited", "Rate limit exceeded; retry in one minute")


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    db = Database(settings.database_path, settings.database_url)

    @asynccontextmanager
    async def lifespan(app):
        db.initialize()
        auth.bootstrap_admin(db, settings)
        stop = asyncio.Event()
        task = (
            asyncio.create_task(
                dispatch.worker_loop(db, settings, stop, app.state.worker_health, app.state.dispatch_wake)
            )
            if settings.worker_enabled
            else None
        )
        try:
            yield
        finally:
            stop.set()
            app.state.dispatch_wake.set()
            if task:
                await task
            db.close()

    app = FastAPI(
        title="Tomato Live",
        version="1.0.0",
        lifespan=lifespan,
        description="Order dispatch, signed mock payments and live delivery tracking. "
        "Money is in integer minor units. Authenticate using a Bearer JWT. "
        "READY enqueues asynchronous dispatch; offer acceptance is separate from pickup.",
        responses={code: {"model": ErrorView} for code in (401, 403, 404, 409, 413, 422, 429, 500, 503)},
    )
    app.state.settings = settings
    app.state.db = db
    app.state.actor_cache = {}
    app.state.worker_health = {"last_tick": None, "error": False, "idle": False}
    app.state.dispatch_wake = asyncio.Event()

    def error_response(request, status, code, message, details=None):
        return JSONResponse(
            status_code=status,
            content={
                "error": {
                    "code": code,
                    "message": message,
                    "details": details,
                    "request_id": getattr(request.state, "request_id", str(uuid.uuid4())),
                }
            },
            headers={"Retry-After": "60"} if status == 429 else None,
        )

    @app.middleware("http")
    async def envelope(request, call_next):
        request.state.request_id = str(uuid.uuid4())
        started = time.monotonic()
        try:
            # Bound even chunked bodies. Replay the cached body through Starlette's wrapped request.
            if request.method in ("POST", "PUT", "PATCH"):
                raw = bytearray()
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > 65536:
                        raise APIError(413, "body_too_large", "Request body exceeds 64 KiB")
                request._body = bytes(raw)
            response = await call_next(request)
            if request.method == "POST" and response.status_code < 400:
                app.state.dispatch_wake.set()
        except APIError as exc:
            response = error_response(request, exc.status, exc.code, exc.message)
        except Exception:
            logger.exception("Unhandled request failure request_id=%s", request.state.request_id)
            response = error_response(request, 500, "internal_error", "An unexpected error occurred")
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Server-Timing"] = f"app;dur={(time.monotonic() - started) * 1000:.1f}"
        return response

    @app.exception_handler(APIError)
    async def api_error(request, exc):
        return error_response(request, exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        details = [{"field": ".".join(map(str, e["loc"])), "message": e["msg"]} for e in exc.errors()]
        return error_response(request, 422, "validation_error", "Request validation failed", details)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return error_response(request, exc.status_code, "http_error", str(exc.detail))

    async def database_error(request, exc):
        logger.error("Database unavailable request_id=%s", request.state.request_id)
        return error_response(request, 503, "database_unavailable", "Service temporarily unavailable; retry")

    for database_exception in DATABASE_ERRORS:
        app.add_exception_handler(database_exception, database_error)

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def home():
        return """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
        <title>Tomato Live · Dispatch API</title><style>
        body{margin:0;background:#141815;color:#f2f3ed;font:18px/1.6 system-ui;padding:12vh 8vw}
        main{max-width:800px}small{color:#b9c9b5;letter-spacing:.15em}h1{font-size:clamp(48px,9vw,100px);
        line-height:1.05;letter-spacing:-.06em;margin:30px 0}b{color:#ff6c50}p{max-width:580px;color:#bdc5bb}
        a{display:inline-block;color:#141815;background:#d7edb8;padding:12px 22px;border-radius:8px;
        text-decoration:none;margin:18px 12px 0 0}a.secondary{background:#2c352e;color:#d7edb8}
        footer{margin-top:80px;border-top:1px solid #394039;padding-top:18px;color:#a3ada0;font-size:14px}
        </style><main><small>TOMATO LIVE / BACKEND</small><h1>Ready. Assigned.<br><b>On the way.</b></h1>
        <p>Transactional order dispatch and live delivery tracking. Durable jobs, capacity-safe rider offers,
        signed payment events, and grounded order support.</p><a href="/docs">Explore the API →</a>
        <a class="secondary" href="/health">Service health</a>
        <footer>FastAPI · Transactional dispatch · Server-Sent Events</footer></main></html>"""

    @app.get("/health", tags=["Operations"])
    def health():
        worker = app.state.worker_health
        healthy = not settings.worker_enabled or (
            worker["last_tick"] is not None
            and (worker["idle"] or time.time() - worker["last_tick"] < 30)
            and not worker["error"]
        )
        return JSONResponse(
            {
                "status": "ok" if healthy else "starting_or_degraded",
                "worker_enabled": settings.worker_enabled,
                "worker": worker,
            },
            status_code=200 if healthy else 503,
        )

    def ip_limit(request, namespace, limit):
        # Trust only the ASGI client, not a user-supplied forwarding header.
        ip = request.client.host if request.client else "unknown"
        rate_limit(db, namespace + ":" + ip, limit)

    @app.post("/api/auth/register", tags=["Authentication"], status_code=201)
    def register(body: Credentials, request: Request):
        ip_limit(request, "register", 10)
        return auth.register(db, settings, body)

    @app.post("/api/auth/login", tags=["Authentication"])
    def login(body: Credentials, request: Request):
        ip_limit(request, "login", 20)
        return auth.login(db, settings, body)

    @app.post("/api/admin/actors", tags=["Authentication"], status_code=201)
    def provision(body: ProvisionActor, actor=Depends(auth.authenticate)):
        auth.require_role(actor, "admin")
        with db.transaction() as conn:
            created = auth.create_actor(conn, body.role, body.location.lat, body.location.lng, body.capacity)
        return {**created, "token": auth.token_for(created, settings)}

    @app.post("/api/eval/actors", tags=["Evaluation"])
    def eval_actors(body: EvalActors, request: Request, x_eval_key: str | None = Header(default=None)):
        if not settings.enable_eval:
            raise APIError(404, "not_found", "Evaluation hooks are disabled")
        if settings.eval_api_key and not hmac.compare_digest(x_eval_key or "", settings.eval_api_key):
            raise APIError(401, "unauthorized", "Invalid evaluation API key")
        ip_limit(request, "eval", 20)
        result = {"riders": [], "restaurants": [], "customers": []}
        with db.transaction() as conn:
            for plural, role, count in (
                ("riders", "rider", body.riders),
                ("restaurants", "restaurant", body.restaurants),
                ("customers", "customer", body.customers),
            ):
                for i in range(count):
                    # Small deterministic spread, within 150m of the requested center.
                    lat = max(-90, min(90, body.near.lat + ((i % 11) - 5) * 0.0001))
                    lng = ((body.near.lng + ((i % 13) - 6) * 0.0001 + 180) % 360) - 180
                    created = auth.create_actor(conn, role, lat, lng, body.rider_capacity)
                    item = {"id": created["id"], "token": auth.token_for(created, settings)}
                    if role == "rider":
                        item["capacity"] = body.rider_capacity
                    result[plural].append(item)
        return result

    @app.post(
        "/api/orders",
        tags=["Orders"],
        status_code=201,
        response_model=OrderView,
        responses={200: {"model": OrderView, "description": "Idempotent replay of an existing order"}},
    )
    def create_order(
        body: CreateOrder,
        idempotency_key: str | None = Header(default=None),
        actor=Depends(auth.authenticate),
    ):
        result, created = orders.create_order(db, settings, actor, body, idempotency_key)
        return JSONResponse(
            result,
            status_code=201 if created else 200,
            headers={"Idempotency-Replayed": str(not created).lower()},
        )

    @app.get("/api/orders/{order_id}", tags=["Orders"], response_model=OrderView)
    def read_order(order_id: str, actor=Depends(auth.authenticate)):
        return tracking.read_snapshot(db, settings, order_id, actor)[0]

    @app.post("/api/orders/{order_id}/status", tags=["Orders"], response_model=OrderView)
    def status(order_id: str, body: StatusUpdate, actor=Depends(auth.authenticate)):
        return orders.change_status(db, settings, actor, order_id, body.status)

    @app.post("/api/riders/{rider_id}/location", tags=["Riders"])
    def location(rider_id: str, body: Location, actor=Depends(auth.authenticate)):
        return dispatch.ingest_location(db, settings, actor, rider_id, body)

    @app.get("/api/riders/{rider_id}/offers", tags=["Riders"], response_model=OffersView)
    def offers(rider_id: str, actor=Depends(auth.authenticate)):
        return dispatch.list_offers(db, settings, actor, rider_id)

    @app.post("/api/riders/{rider_id}/offers/{offer_id}/accept", tags=["Riders"], response_model=OrderView)
    def accept(rider_id: str, offer_id: str, actor=Depends(auth.authenticate)):
        return dispatch.accept_offer(db, settings, actor, rider_id, offer_id)

    @app.post(
        "/api/payments/webhook",
        tags=["Payments"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["id", "type", "data"],
                            "properties": {
                                "id": {"type": "string"},
                                "type": {"type": "string", "enum": ["payment.succeeded"]},
                                "data": {
                                    "type": "object",
                                    "required": ["order_id", "amount"],
                                    "properties": {
                                        "order_id": {"type": "string"},
                                        "amount": {"type": "integer", "minimum": 1},
                                    },
                                },
                            },
                        }
                    }
                },
            }
        },
    )
    async def webhook(request: Request, x_signature: str | None = Header(default=None)):
        raw = await request.body()
        return await asyncio.to_thread(payments.process_webhook, db, settings, raw, x_signature)

    @app.get(
        "/api/orders/{order_id}/track",
        tags=["Tracking"],
        responses={200: {"content": {"text/event-stream": {}}, "description": "SSE snapshots and updates"}},
    )
    async def track(
        order_id: str,
        request: Request,
        last_event_id: str | None = Header(default=None),
        actor=Depends(auth.authenticate),
    ):
        state, latest = await asyncio.to_thread(tracking.read_snapshot, db, settings, order_id, actor)
        if last_event_id is not None and (not last_event_id.isdecimal() or len(last_event_id) > 18):
            raise APIError(422, "invalid_cursor", "Last-Event-ID must be a nonnegative integer")
        cursor = int(last_event_id) if last_event_id is not None else latest

        # If retention has removed the requested history, reset to a consistent current snapshot.
        def oldest_event():
            with db.read() as conn:
                return conn.execute("SELECT MIN(id) FROM events WHERE order_id=?", (order_id,)).fetchone()[0]

        oldest = await asyncio.to_thread(oldest_event)
        reset = last_event_id is None or cursor > latest or (oldest is not None and cursor < oldest)
        if reset:
            cursor = latest

        async def stream():
            nonlocal cursor
            started = time.monotonic()
            heartbeat = started
            if reset:
                yield f"id: {latest}\nevent: snapshot\ndata: {json.dumps(state)}\n\n"
            while time.monotonic() - started < 3600 and time.time() < actor["token_exp"]:
                if await request.is_disconnected():
                    break
                events = await asyncio.to_thread(tracking.read_events, db, order_id, cursor)
                for event in events:
                    cursor = event["id"]
                    yield f"id: {cursor}\nevent: {event['type']}\ndata: {event['payload']}\n\n"
                if time.monotonic() - heartbeat > 15:
                    yield ": heartbeat\n\n"
                    heartbeat = time.monotonic()
                await asyncio.sleep(0.5)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/support/ask", tags=["Support"])
    def ask(body: SupportQuestion, actor=Depends(auth.authenticate)):
        rate_limit(db, "support:" + actor["id"], 30)
        return support.ask_support(db, settings, actor, body)

    @app.get("/api/admin/delays", tags=["Operations"])
    def delays(actor=Depends(auth.authenticate)):
        return support.ops_delays(db, settings, actor)

    @app.get("/api/admin/metrics", tags=["Operations"])
    def metrics(actor=Depends(auth.authenticate)):
        auth.require_role(actor, "admin")
        with db.read() as conn:
            queued = conn.execute("SELECT COUNT(*),MIN(run_at) FROM dispatch_jobs").fetchone()
            return {
                "dispatch_queue_depth": queued[0],
                "dispatch_queue_lag_seconds": max(0, time.time() - queued[1]) if queued[1] else 0,
                "online_riders": conn.execute(
                    "SELECT COUNT(*) FROM riders WHERE last_seen>?",
                    (time.time() - settings.rider_offline_seconds,),
                ).fetchone()[0],
                "worker": app.state.worker_health,
            }

    return app


app = create_app()
