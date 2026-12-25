import hashlib
import hmac
import json
import re
import time

from pydantic import ValidationError

from app.errors import APIError
from app.models import PaymentEvent
from app.tracking import emit, get_order


def process_webhook(db, settings, raw, signature):
    try:
        fields = (signature or "").split(",")
        if len(fields) != 2:
            raise ValueError
        parts = dict(part.split("=", 1) for part in fields)
        timestamp = int(parts["t"])
        supplied = parts["v1"]
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", supplied):
            raise ValueError
    except (ValueError, KeyError):
        raise APIError(401, "invalid_signature", "Malformed payment signature") from None
    expected = hmac.new(
        settings.payment_webhook_secret.encode(), str(timestamp).encode() + b"." + raw, hashlib.sha256
    ).hexdigest()
    if abs(time.time() - timestamp) > settings.webhook_tolerance_seconds or not hmac.compare_digest(
        expected, supplied
    ):
        raise APIError(401, "invalid_signature", "Invalid or expired payment signature")
    try:
        event = PaymentEvent.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        raise APIError(
            422, "invalid_payment_event", "Payment event does not match the documented schema"
        ) from None
    body_hash = hashlib.sha256(raw).hexdigest()
    with db.transaction() as conn:
        now = time.time()
        previous = conn.execute("SELECT body_hash FROM payment_events WHERE id=?", (event.id,)).fetchone()
        if previous:
            if previous["body_hash"] != body_hash:
                raise APIError(409, "event_conflict", "Event ID was already used with a different payload")
            # Acknowledge provider retries without replaying any side effects.
            return {"received": True, "duplicate": True}
        order = get_order(conn, event.data.order_id)
        if event.data.amount != order["total"]:
            raise APIError(409, "amount_mismatch", "Payment amount does not match the order total")
        if order["status"] == "CANCELLED":
            raise APIError(409, "order_cancelled", "Cancelled orders cannot receive a new payment")
        conn.execute("INSERT INTO payment_events VALUES(?,?,?,?)", (event.id, body_hash, order["id"], now))
        if not order["paid"]:
            conn.execute("UPDATE orders SET paid=1,updated_at=? WHERE id=?", (now, order["id"]))
            emit(conn, order["id"], "payment", settings, now)
    return {"received": True, "duplicate": False}
