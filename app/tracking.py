import json
import math
import time

from app.errors import APIError


def distance_km(lat1, lng1, lat2, lng2):
    lat1, lng1, lat2, lng2 = map(math.radians, (lat1, lng1, lat2, lng2))
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 6371 * 2 * math.asin(min(1, math.sqrt(a)))


def get_order(conn, order_id):
    order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order:
        raise APIError(404, "order_not_found", "Order not found")
    return order


def authorize_order(actor, order):
    allowed = (
        actor["role"] == "admin"
        or (actor["role"] == "customer" and actor["id"] == order["customer_id"])
        or (actor["role"] == "restaurant" and actor["id"] == order["restaurant_id"])
        or (actor["role"] == "rider" and actor["id"] == order["rider_id"])
    )
    if not allowed:
        raise APIError(403, "forbidden", "You do not have access to this order")


def snapshot(conn, order, settings, now=None):
    now = time.time() if now is None else now
    result = dict(order)
    result["items"] = json.loads(result["items"])
    result["paid"] = bool(result["paid"])
    result["delivery_location"] = {"lat": result.pop("delivery_lat"), "lng": result.pop("delivery_lng")}
    result["pickup_location"] = {"lat": result.pop("pickup_lat"), "lng": result.pop("pickup_lng")}
    result["rider_location"] = None
    result["eta_seconds"] = None
    result["eta_kind"] = "unavailable"
    result["as_of"] = now
    if order["status"] == "DELIVERED":
        result["eta_seconds"] = 0
    if order["rider_id"] and order["status"] not in ("DELIVERED", "CANCELLED"):
        rider = conn.execute("SELECT * FROM riders WHERE id=?", (order["rider_id"],)).fetchone()
        online = now - rider["last_seen"] < settings.rider_offline_seconds
        result["rider_location"] = {
            "lat": rider["lat"],
            "lng": rider["lng"],
            "online": online,
            "last_seen": rider["last_seen"],
        }
        if online:
            if order["status"] == "PICKED_UP":
                distance = distance_km(
                    rider["lat"], rider["lng"], order["delivery_lat"], order["delivery_lng"]
                )
                handling = 30
            else:
                distance = distance_km(rider["lat"], rider["lng"], order["pickup_lat"], order["pickup_lng"])
                distance += distance_km(
                    order["pickup_lat"], order["pickup_lng"], order["delivery_lat"], order["delivery_lng"]
                )
                handling = 120
            # 1.3 road-distance factor, 18 km/h, plus handling and another active stop.
            result["eta_seconds"] = math.ceil(
                distance * 1.3 / 18 * 3600 + handling + max(0, rider["load"] - 1) * 120
            )
            result["eta_kind"] = "estimate"
    return result


def emit(conn, order_id, kind, settings, now=None):
    now = time.time() if now is None else now
    state = snapshot(conn, get_order(conn, order_id), settings, now)
    conn.execute(
        "INSERT INTO events(order_id,type,payload,created_at) VALUES(?,?,?,?)",
        (order_id, kind, json.dumps(state, separators=(",", ":")), now),
    )


def read_snapshot(db, settings, order_id, actor):
    with db.read() as conn:
        conn.execute("BEGIN")
        order = get_order(conn, order_id)
        authorize_order(actor, order)
        state = snapshot(conn, order, settings)
        event_id = conn.execute(
            "SELECT COALESCE(MAX(id),0) FROM events WHERE order_id=?", (order_id,)
        ).fetchone()[0]
        return state, event_id


def read_events(db, order_id, after):
    with db.read() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT id,type,payload FROM events WHERE order_id=? AND id>? ORDER BY id LIMIT 100",
                (order_id, after),
            )
        ]
