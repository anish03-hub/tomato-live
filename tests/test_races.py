import time
from concurrent.futures import ThreadPoolExecutor

from conftest import actors, headers, ready
from test_api import accept, offered, tick

from app.db import Database
from app.dispatch import dispatch_once


def assert_invariants(client):
    with client.app.state.db.read() as conn:
        assert not conn.execute(
            "SELECT order_id FROM offers WHERE status='ACCEPTED' GROUP BY order_id HAVING COUNT(*)>1"
        ).fetchall()
        for rider in conn.execute("SELECT * FROM riders"):
            active = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",
                (rider["id"],),
            ).fetchone()[0]
            reserved = conn.execute(
                "SELECT COUNT(*) FROM offers WHERE rider_id=? AND status='PENDING'", (rider["id"],)
            ).fetchone()[0]
            assert active == rider["load"]
            assert reserved == rider["reserved"]
            assert active + reserved <= rider["capacity"]


def test_100_riders_300_orders_parallel_workers_and_acceptance(client):
    pool = actors(client, riders=100, capacity=2)
    with ThreadPoolExecutor(max_workers=12) as executor:
        orders = list(executor.map(lambda _: ready(client, pool), range(300)))
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(lambda _: tick(client), range(16)))
    assert_invariants(client)
    offers = offered(client, pool)
    assert len(offers) == 200
    with ThreadPoolExecutor(max_workers=16) as executor:
        results = list(executor.map(lambda pair: accept(client, pair), offers + offers))
    assert all(r.status_code == 200 for r in results)
    assert_invariants(client)
    assert len({r.json()["id"] for r in results}) == 200

    def finish(pair):
        rider, offer = pair
        for status in ("PICKED_UP", "DELIVERED"):
            result = client.post(
                f"/api/orders/{offer['order_id']}/status", headers=headers(rider), json={"status": status}
            )
            assert result.status_code == 200, result.text

    with ThreadPoolExecutor(max_workers=12) as executor:
        list(executor.map(finish, offers))
    # Advance due jobs, but keep actual rider freshness and offer acceptance deadlines.
    with client.app.state.db.transaction() as conn:
        conn.execute("UPDATE dispatch_jobs SET run_at=?", (time.time() - 1,))
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(lambda _: tick(client), range(8)))
    remaining = offered(client, pool)
    assert len(remaining) == 100
    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(lambda pair: accept(client, pair), remaining))
    assert all(r.status_code == 200 for r in results)
    assert_invariants(client)
    assert len(orders) == 300


def test_durable_queue_survives_new_database_instance(client):
    pool = actors(client)
    ready(client, pool)
    replacement_db = Database(client.app.state.settings.database_path)
    replacement_db.initialize()
    dispatch_once(replacement_db, client.app.state.settings)
    assert len(offered(client, pool)) == 1


def test_accept_cancel_worker_race(client):
    pool = actors(client, riders=1, capacity=1)
    order = ready(client, pool)
    tick(client)
    pair = offered(client, pool)[0]

    def cancel():
        return client.post(
            f"/api/orders/{order['id']}/status",
            headers=headers(pool["restaurants"][0]),
            json={"status": "CANCELLED"},
        )

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [
            executor.submit(accept, client, pair),
            executor.submit(cancel),
            executor.submit(tick, client),
        ]
        results = [f.result() for f in futures]
    assert results[0].status_code in (200, 409)
    assert results[1].status_code == 200
    assert_invariants(client)
    state = client.get(f"/api/orders/{order['id']}", headers=headers(pool["customers"][0])).json()
    assert state["status"] == "CANCELLED"
