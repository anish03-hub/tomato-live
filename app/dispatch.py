import asyncio
import logging
import math
import time
import uuid

from app.auth import own_rider
from app.errors import APIError
from app.tracking import distance_km, emit, get_order, snapshot

logger = logging.getLogger(__name__)


def expire_offer(conn, offer, now):
    conn.execute("UPDATE offers SET status='EXPIRED' WHERE id=? AND status='PENDING'", (offer["id"],))
    conn.execute("UPDATE riders SET reserved=reserved-1 WHERE id=?", (offer["rider_id"],))
    conn.execute("UPDATE dispatch_jobs SET run_at=? WHERE order_id=?", (now, offer["order_id"]))


def nearest_rider(conn, order, settings, now):
    radius = settings.dispatch_radius_km
    lat, lng = order["pickup_lat"], order["pickup_lng"]
    dlat = radius / 110.574
    max_lat = min(90, abs(lat) + dlat)
    dlng = min(180, radius / (111.32 * max(0.000001, math.cos(math.radians(max_lat)))))
    # Split a longitude window crossing the dateline; final Haversine filtering is exact.
    ranges = [(lng - dlng, lng + dlng)]
    if lng - dlng < -180:
        ranges = [(-180, lng + dlng), (lng - dlng + 360, 180)]
    elif lng + dlng > 180:
        ranges = [(lng - dlng, 180), (-180, lng + dlng - 360)]
    candidates = {}
    for low, high in ranges:
        if getattr(conn, "dialect", "sqlite") == "postgres":
            spatial_sql = "SELECT r.* FROM riders r WHERE r.location <@ box(point(?,?),point(?,?))"
            bounds = (low, lat - dlat, high, lat + dlat)
        else:
            spatial_sql = """SELECT r.* FROM rider_geo g JOIN riders r ON r.spatial_id=g.spatial_id
              WHERE g.min_lat<=? AND g.max_lat>=? AND g.min_lng<=? AND g.max_lng>=?"""
            bounds = (lat + dlat, lat - dlat, high, low)
        rows = conn.execute(
            spatial_sql
            + """
          AND r.last_seen>? AND r.load+r.reserved<r.capacity
          AND NOT EXISTS(SELECT 1 FROM offers o WHERE o.order_id=? AND o.rider_id=r.id AND o.created_at>?)""",
            (*bounds, now - settings.rider_offline_seconds, order["id"], now - 90),
        ).fetchall()
        candidates.update({r["id"]: r for r in rows})
    ranked = [(distance_km(lat, lng, r["lat"], r["lng"]), r["id"]) for r in candidates.values()]
    return next((rider_id for distance, rider_id in sorted(ranked) if distance <= radius), None)


def dispatch_once(db, settings, now=None):
    with db.transaction() as conn:
        now = time.time() if now is None else now
        expired = conn.execute(
            """SELECT o.* FROM offers o JOIN riders r ON r.id=o.rider_id
            WHERE o.status='PENDING' AND (o.expires_at<=? OR r.last_seen<=?)""",
            (now, now - settings.rider_offline_seconds),
        ).fetchall()
        for offer in expired:
            expire_offer(conn, offer, now)
        silent = conn.execute(
            "SELECT id FROM riders WHERE online=1 AND last_seen<=?", (now - settings.rider_offline_seconds,)
        ).fetchall()
        for rider in silent:
            conn.execute("UPDATE riders SET online=0 WHERE id=?", (rider["id"],))
            for order in conn.execute(
                "SELECT id FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')", (rider["id"],)
            ).fetchall():
                emit(conn, order["id"], "rider_offline", settings, now)
        jobs = conn.execute(
            "SELECT * FROM dispatch_jobs WHERE run_at<=? ORDER BY run_at,order_id LIMIT ?",
            (now, 5 if db.postgres else 50),
        ).fetchall()
        for job in jobs:
            order = get_order(conn, job["order_id"])
            if order["status"] != "READY" or order["rider_id"]:
                conn.execute("DELETE FROM dispatch_jobs WHERE order_id=?", (order["id"],))
                continue
            if conn.execute(
                "SELECT 1 FROM offers WHERE order_id=? AND status='PENDING'", (order["id"],)
            ).fetchone():
                continue
            rider_id = nearest_rider(conn, order, settings, now)
            if rider_id:
                expires = now + settings.offer_ttl_seconds
                conn.execute("UPDATE riders SET reserved=reserved+1 WHERE id=?", (rider_id,))
                conn.execute(
                    "INSERT INTO offers VALUES(?,?,?,'PENDING',?,?)",
                    (str(uuid.uuid4()), order["id"], rider_id, now, expires),
                )
                conn.execute(
                    "UPDATE dispatch_jobs SET run_at=?,attempts=attempts+1 WHERE order_id=?",
                    (expires, order["id"]),
                )
            else:
                conn.execute(
                    "UPDATE dispatch_jobs SET run_at=?,attempts=attempts+1 WHERE order_id=?",
                    (now + 1, order["id"]),
                )
        active = conn.execute("""SELECT EXISTS(SELECT 1 FROM dispatch_jobs)
            OR EXISTS(SELECT 1 FROM orders WHERE rider_id IS NOT NULL AND status IN ('READY','PICKED_UP'))""").fetchone()[
            0
        ]
    return bool(active)


def accept_offer(db, settings, actor, rider_id, offer_id):
    own_rider(actor, rider_id)
    error = None
    result = None
    with db.transaction() as conn:
        # Take the time after acquiring the write lock; lock contention cannot extend a deadline.
        now = time.time()
        offer = conn.execute(
            "SELECT * FROM offers WHERE id=? AND rider_id=?", (offer_id, rider_id)
        ).fetchone()
        if not offer:
            raise APIError(404, "offer_not_found", "Offer not found")
        order = get_order(conn, offer["order_id"])
        if offer["status"] == "ACCEPTED":
            return snapshot(conn, order, settings)
        if offer["status"] != "PENDING":
            raise APIError(409, "offer_unavailable", "Offer has expired or been cancelled")
        rider = conn.execute("SELECT * FROM riders WHERE id=?", (rider_id,)).fetchone()
        if offer["expires_at"] <= now or rider["last_seen"] <= now - settings.rider_offline_seconds:
            expire_offer(conn, offer, now)
            error = APIError(409, "offer_expired", "Offer expired; wait for a new offer")
        elif order["status"] != "READY" or order["rider_id"]:
            raise APIError(409, "order_unavailable", "Order is no longer available")
        else:
            conn.execute("UPDATE riders SET reserved=reserved-1,load=load+1 WHERE id=?", (rider_id,))
            conn.execute("UPDATE offers SET status='ACCEPTED' WHERE id=?", (offer_id,))
            conn.execute("UPDATE orders SET rider_id=?,updated_at=? WHERE id=?", (rider_id, now, order["id"]))
            conn.execute("DELETE FROM dispatch_jobs WHERE order_id=?", (order["id"],))
            emit(conn, order["id"], "assignment", settings, now)
            result = snapshot(conn, get_order(conn, order["id"]), settings)
    if error:
        raise error
    return result


def list_offers(db, settings, actor, rider_id):
    own_rider(actor, rider_id)
    now = time.time()
    with db.read() as conn:
        rows = conn.execute(
            """SELECT o.id AS offer_id,o.order_id,o.expires_at FROM offers o
            JOIN riders r ON r.id=o.rider_id WHERE o.rider_id=? AND o.status='PENDING'
            AND o.expires_at>? AND r.last_seen>? ORDER BY o.created_at""",
            (rider_id, now, now - settings.rider_offline_seconds),
        ).fetchall()
        return {"offers": [dict(row) for row in rows]}


def ingest_location(db, settings, actor, rider_id, body):
    own_rider(actor, rider_id)
    with db.transaction() as conn:
        now = time.time()
        recorded = now if body.recorded_at is None else body.recorded_at
        if recorded > now + 30 or recorded <= now - settings.rider_offline_seconds:
            raise APIError(
                422, "stale_location", "recorded_at must be recent and no more than 30s in the future"
            )
        rider = conn.execute("SELECT * FROM riders WHERE id=?", (rider_id,)).fetchone()
        if not rider:
            raise APIError(404, "rider_not_found", "Rider not found")
        if recorded <= rider["client_timestamp"]:
            return {"accepted": False, "reason": "out_of_order", "last_seen": rider["last_seen"]}
        conn.execute(
            "UPDATE riders SET lat=?,lng=?,last_seen=?,client_timestamp=?,online=1 WHERE id=?",
            (body.lat, body.lng, now, recorded, rider_id),
        )
        for order in conn.execute(
            "SELECT id FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')", (rider_id,)
        ).fetchall():
            emit(conn, order["id"], "location", settings, now)
        return {"accepted": True, "last_seen": now, "online": True}


async def worker_loop(db, settings, stop, health, wake):
    last_cleanup = 0
    while not stop.is_set():
        wake.clear()
        delay = 1
        try:
            active = await asyncio.to_thread(dispatch_once, db, settings)
            health["last_tick"] = time.time()
            health["error"] = False
            health["idle"] = not active
            delay = 0.25 if active else settings.worker_idle_seconds
            if time.time() - last_cleanup > 60:
                await asyncio.to_thread(cleanup, db, settings)
                last_cleanup = time.time()
        except Exception:
            health["error"] = True
            logger.exception("Dispatch worker tick failed; durable jobs will retry")
        try:
            await asyncio.wait_for(wake.wait(), timeout=delay)
        except TimeoutError:
            pass


def cleanup(db, settings):
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM events WHERE id IN (SELECT id FROM events WHERE created_at<? LIMIT 5000)",
            (time.time() - settings.event_retention_seconds,),
        )
        conn.execute('DELETE FROM rate_limits WHERE "window"<?', (int(time.time() // 60) - 2,))
