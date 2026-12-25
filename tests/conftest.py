import hashlib
import hmac
import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture
def client(tmp_path):
    settings = Settings(database_path=str(tmp_path / "test.db"), enable_eval=True, worker_enabled=False)
    with TestClient(create_app(settings)) as client:
        yield client


def headers(actor):
    return {"Authorization": "Bearer " + actor["token"]}


def actors(client, riders=2, restaurants=1, customers=2, capacity=2):
    response = client.post(
        "/api/eval/actors",
        json={
            "riders": riders,
            "restaurants": restaurants,
            "customers": customers,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": capacity,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def order_body(restaurant):
    return {
        "restaurant_id": restaurant["id"],
        "delivery_location": {"lat": 12.98, "lng": 77.60},
        "items": [{"name": "Tomato bowl", "quantity": 2, "unit_price": 12000}],
    }


def place(client, pool, key=None):
    response = client.post(
        "/api/orders",
        headers={**headers(pool["customers"][0]), "Idempotency-Key": key or str(uuid.uuid4())},
        json=order_body(pool["restaurants"][0]),
    )
    assert response.status_code in (200, 201), response.text
    return response.json()


def signed_event(client, order, event_id=None, amount=None, timestamp=None):
    timestamp = int(time.time()) if timestamp is None else timestamp
    body = json.dumps(
        {
            "id": event_id or str(uuid.uuid4()),
            "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": amount or order["total"]},
        }
    ).encode()
    signature = hmac.new(
        client.app.state.settings.payment_webhook_secret.encode(),
        str(timestamp).encode() + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    return body, {"X-Signature": f"t={timestamp},v1={signature}", "Content-Type": "application/json"}


def ready(client, pool):
    order = place(client, pool)
    raw, signature = signed_event(client, order)
    assert client.post("/api/payments/webhook", content=raw, headers=signature).status_code == 200
    for status in ("ACCEPTED", "READY"):
        response = client.post(
            f"/api/orders/{order['id']}/status",
            headers=headers(pool["restaurants"][0]),
            json={"status": status},
        )
        assert response.status_code == 200, response.text
    return response.json()
