import hashlib
import json
import time
import uuid

from app.auth import require_role
from app.errors import APIError
from app.tracking import authorize_order, emit, get_order, snapshot

NEXT = {"PLACED": "ACCEPTED", "ACCEPTED": "READY", "READY": "PICKED_UP", "PICKED_UP": "DELIVERED"}


def create_order(db, settings, actor, body, key):
    require_role(actor, "customer")
    if not key or not 1 <= len(key) <= 200 or not key.strip():
        raise APIError(422, "idempotency_key_required", "Provide an Idempotency-Key of 1–200 characters")
    data = body.model_dump()
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    total = sum(item.quantity * item.unit_price for item in body.items)
    if total > 100_000_000 or (body.total is not None and body.total != total):
        raise APIError(422, "invalid_total", "Total must equal the item sum, in integer minor currency units")
    now = time.time()
    with db.transaction() as conn:
        prior = conn.execute(
            "SELECT * FROM idempotency WHERE customer_id=? AND key=?", (actor["id"], key)
        ).fetchone()
        if prior:
            if prior["request_hash"] != fingerprint:
                raise APIError(409, "idempotency_conflict", "This key was used with a different request")
            return snapshot(conn, get_order(conn, prior["order_id"]), settings), False
        restaurant = conn.execute(
            "SELECT * FROM actors WHERE id=? AND role='restaurant'", (body.restaurant_id,)
        ).fetchone()
        if not restaurant:
            raise APIError(404, "restaurant_not_found", "Restaurant not found")
        order_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO orders(id,customer_id,restaurant_id,status,total,items,delivery_lat,
                     delivery_lng,pickup_lat,pickup_lng,created_at,updated_at,promised_at)
                     VALUES(?,?,?,'PLACED',?,?,?,?,?,?,?,?,?)""",
            (
                order_id,
                actor["id"],
                body.restaurant_id,
                total,
                json.dumps(data["items"]),
                body.delivery_location.lat,
                body.delivery_location.lng,
                restaurant["lat"],
                restaurant["lng"],
                now,
                now,
                now + 2700,
            ),
        )
        conn.execute("INSERT INTO idempotency VALUES(?,?,?,?)", (actor["id"], key, fingerprint, order_id))
        emit(conn, order_id, "status", settings, now)
        return snapshot(conn, get_order(conn, order_id), settings), True


def change_status(db, settings, actor, order_id, target):
    now = time.time()
    with db.transaction() as conn:
        order = get_order(conn, order_id)
        authorize_order(actor, order)
        if target in ("ACCEPTED", "READY"):
            require_role(actor, "restaurant", "admin")
        elif target in ("PICKED_UP", "DELIVERED"):
            require_role(actor, "rider", "admin")
        else:
            require_role(actor, "customer", "restaurant", "admin")
        if order["status"] == target:
            return snapshot(conn, order, settings)
        if target == "CANCELLED":
            allowed = (
                ("PLACED", "ACCEPTED") if actor["role"] == "customer" else ("PLACED", "ACCEPTED", "READY")
            )
            if order["status"] not in allowed:
                raise APIError(409, "illegal_transition", "Cancellation is not permitted at this stage")
            pending = conn.execute(
                "SELECT * FROM offers WHERE order_id=? AND status='PENDING'", (order_id,)
            ).fetchall()
            for offer in pending:
                conn.execute("UPDATE riders SET reserved=reserved-1 WHERE id=?", (offer["rider_id"],))
            conn.execute(
                "UPDATE offers SET status='CANCELLED' WHERE order_id=? AND status='PENDING'", (order_id,)
            )
            conn.execute("DELETE FROM dispatch_jobs WHERE order_id=?", (order_id,))
        elif NEXT.get(order["status"]) != target:
            raise APIError(409, "illegal_transition", f"Cannot change {order['status']} to {target}")
        if target == "ACCEPTED" and not order["paid"]:
            raise APIError(409, "payment_required", "Payment must succeed before restaurant acceptance")
        if target in ("PICKED_UP", "DELIVERED") and not order["rider_id"]:
            raise APIError(409, "rider_required", "An assigned rider is required")
        if target in ("DELIVERED", "CANCELLED") and order["rider_id"]:
            conn.execute("UPDATE riders SET load=load-1 WHERE id=?", (order["rider_id"],))
        conn.execute(
            "UPDATE orders SET status=?,updated_at=?,ready_at=CASE WHEN ?='READY' THEN ? ELSE ready_at END"
            " WHERE id=?",
            (target, now, target, now, order_id),
        )
        if target == "READY":
            # Persist the work atomically; no nearest-rider search happens in this HTTP operation.
            conn.execute("INSERT INTO dispatch_jobs(order_id,run_at) VALUES(?,?)", (order_id, now))
        emit(conn, order_id, "status", settings, now)
        return snapshot(conn, get_order(conn, order_id), settings)
