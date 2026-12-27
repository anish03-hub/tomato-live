"""Opt-in tests against a disposable PostgreSQL project; never truncate shared tables."""

import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import actors, headers, place, ready, signed_event
from fastapi.testclient import TestClient
from test_api import accept, offered, tick

from app.config import Settings
from app.main import create_app


@pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_TESTS") != "true", reason="Set RUN_POSTGRES_TESTS=true with DATABASE_URL"
)
def test_postgres_transactions_spatial_search_and_restart():
    settings = Settings.from_env()
    assert settings.database_url, "Use an isolated PostgreSQL project for this integration test"
    settings.worker_enabled = False
    settings.enable_eval = True
    with TestClient(create_app(settings)) as client:
        pool = actors(client, riders=3, capacity=2)
        # Use distinct coordinates so earlier synthetic actors cannot receive these offers.
        latitude = 30 + (time.time() % 1000) / 10000
        with client.app.state.db.transaction() as conn:
            conn.execute(
                "UPDATE actors SET lat=?,lng=10 WHERE id=?", (latitude, pool["restaurants"][0]["id"])
            )
            for i, rider in enumerate(pool["riders"]):
                conn.execute("UPDATE riders SET lat=?,lng=10 WHERE id=?", (latitude + i * 0.001, rider["id"]))
        with ThreadPoolExecutor(max_workers=4) as executor:
            duplicate = list(executor.map(lambda _: place(client, pool, "postgres-race"), range(4)))
        assert len({order["id"] for order in duplicate}) == 1
        unpaid = duplicate[0]
        raw, signature = signed_event(client, unpaid)
        assert (
            client.post("/api/payments/webhook", content=raw, headers=signature).json()["duplicate"] is False
        )
        assert (
            client.post("/api/payments/webhook", content=raw, headers=signature).json()["duplicate"] is True
        )
        assert (
            client.post(
                f"/api/orders/{unpaid['id']}/status",
                headers=headers(pool["customers"][0]),
                json={"status": "CANCELLED"},
            ).status_code
            == 200
        )
        orders = [ready(client, pool) for _ in range(7)]
        with client.app.state.db.transaction() as conn:
            for rider in pool["riders"]:
                conn.execute("UPDATE riders SET last_seen=? WHERE id=?", (time.time(), rider["id"]))
        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(lambda _: tick(client), range(2)))
        pairs = offered(client, pool)
        assert len(pairs) == 6  # All six slots reserved; seventh order waits.
        with ThreadPoolExecutor(max_workers=6) as executor:
            results = list(executor.map(lambda pair: accept(client, pair), pairs + pairs))
        assert all(result.status_code == 200 for result in results), [r.text for r in results]
        assert len({result.json()["id"] for result in results}) == 6
        with client.app.state.db.read() as conn:
            for rider in pool["riders"]:
                row = conn.execute(
                    "SELECT load,reserved,capacity FROM riders WHERE id=?", (rider["id"],)
                ).fetchone()
                assert row["load"] == 2 and row["reserved"] == 0 and row["capacity"] == 2
        for rider, offer in pairs:
            ping = client.post(
                f"/api/riders/{rider['id']}/location",
                headers=headers(rider),
                json={"lat": latitude, "lng": 10},
            )
            assert ping.status_code == 200
            tracked = client.get(f"/api/orders/{offer['order_id']}", headers=headers(pool["customers"][0]))
            assert tracked.status_code == 200 and tracked.json()["eta_seconds"] > 0
        # Cancel only this test's orders to release every reservation and active slot.
        for order in orders:
            response = client.post(
                f"/api/orders/{order['id']}/status",
                headers=headers(pool["restaurants"][0]),
                json={"status": "CANCELLED"},
            )
            assert response.status_code == 200
        with client.app.state.db.read() as conn:
            for rider in pool["riders"]:
                row = conn.execute("SELECT load,reserved FROM riders WHERE id=?", (rider["id"],)).fetchone()
                assert row["load"] == row["reserved"] == 0
    # A fresh application/pool reads the same durable order and payment state.
    with TestClient(create_app(settings)) as restarted:
        restored = restarted.get(f"/api/orders/{unpaid['id']}", headers=headers(pool["customers"][0]))
        assert restored.status_code == 200
        assert restored.json()["status"] == "CANCELLED" and restored.json()["paid"] is True
