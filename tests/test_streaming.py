import asyncio
import hashlib
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import time

import httpx
import pytest


@pytest.fixture
def live_server(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {
        **os.environ,
        "DATABASE_PATH": str(tmp_path / "live.db"),
        "DATABASE_URL": "",
        "ENABLE_EVAL": "true",
        "WORKER_ENABLED": "true",
        "JWT_SECRET": secrets.token_urlsafe(48),
        "EVAL_API_KEY": "",
        "PAYMENT_WEBHOOK_SECRET": "whsec_aiopen_r2_test",
        "OPENAI_API_KEY": "",
    }
    with (tmp_path / "server.log").open("w") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--no-access-log",
            ],
            env=env,
            stdout=log,
            stderr=log,
        )
        url = f"http://127.0.0.1:{port}"
        try:
            for _ in range(100):
                try:
                    if httpx.get(url + "/health", timeout=0.5).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.05)
            else:
                pytest.fail((tmp_path / "server.log").read_text())
            yield url
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def test_real_http_worker_stream_and_reconnect(live_server):
    async def run():
        async with httpx.AsyncClient(base_url=live_server, timeout=10) as client:
            response = await client.post(
                "/api/eval/actors",
                json={
                    "riders": 1,
                    "restaurants": 1,
                    "customers": 2,
                    "near": {"lat": 12.97, "lng": 77.59},
                    "rider_capacity": 2,
                },
            )
            pool = response.json()
            customer, restaurant, rider = pool["customers"][0], pool["restaurants"][0], pool["riders"][0]
            ch = {"Authorization": "Bearer " + customer["token"]}
            rh = {"Authorization": "Bearer " + rider["token"]}
            resth = {"Authorization": "Bearer " + restaurant["token"]}
            response = await client.post(
                "/api/orders",
                headers={**ch, "Idempotency-Key": "stream-test"},
                json={
                    "restaurant_id": restaurant["id"],
                    "items": [{"name": "Food", "quantity": 1, "unit_price": 100}],
                    "delivery_location": {"lat": 12.98, "lng": 77.60},
                },
            )
            order = response.json()
            track_url = f"/api/orders/{order['id']}/track"
            foreign = await client.get(
                track_url, headers={"Authorization": "Bearer " + pool["customers"][1]["token"]}
            )
            assert foreign.status_code == 403
            assert (
                await client.get(track_url, headers={**ch, "Last-Event-ID": "invalid"})
            ).status_code == 422

            async def next_event(lines):
                result = {}
                async for line in lines:
                    if not line and "data" in result:
                        result["data"] = json.loads(result["data"])
                        return result
                    if ": " in line:
                        key, value = line.split(": ", 1)
                        result[key] = value

            async with client.stream("GET", track_url, headers=ch) as stream:
                assert stream.status_code == 200
                assert "text/event-stream" in stream.headers["content-type"]
                lines = stream.aiter_lines()
                first = await asyncio.wait_for(next_event(lines), 5)
                assert first["event"] == "snapshot" and first["data"]["status"] == "PLACED"
                initial_id = first["id"]
                raw = json.dumps(
                    {
                        "id": "live-payment",
                        "type": "payment.succeeded",
                        "data": {"order_id": order["id"], "amount": 100},
                    }
                ).encode()
                stamp = str(int(time.time()))
                sig = hmac.new(
                    b"whsec_aiopen_r2_test", stamp.encode() + b"." + raw, hashlib.sha256
                ).hexdigest()
                assert (
                    await client.post(
                        "/api/payments/webhook",
                        content=raw,
                        headers={"X-Signature": f"t={stamp},v1={sig}", "Content-Type": "application/json"},
                    )
                ).status_code == 200
                for status in ("ACCEPTED", "READY"):
                    assert (
                        await client.post(
                            f"/api/orders/{order['id']}/status", headers=resth, json={"status": status}
                        )
                    ).status_code == 200
                for _ in range(30):
                    offered = (await client.get(f"/api/riders/{rider['id']}/offers", headers=rh)).json()[
                        "offers"
                    ]
                    if offered:
                        break
                    await asyncio.sleep(0.1)
                assert offered
                accepted = await client.post(
                    f"/api/riders/{rider['id']}/offers/{offered[0]['offer_id']}/accept", headers=rh
                )
                assert accepted.status_code == 200
                await client.post(
                    f"/api/riders/{rider['id']}/location", headers=rh, json={"lat": 12.975, "lng": 77.595}
                )
                events = []
                while "location" not in events:
                    event = await asyncio.wait_for(next_event(lines), 5)
                    events.append(event["event"])
                assert "payment" in events and "assignment" in events and "status" in events
                assert event["data"]["eta_seconds"] > 0
            async with client.stream("GET", track_url, headers={**ch, "Last-Event-ID": initial_id}) as stream:
                replay = await asyncio.wait_for(next_event(stream.aiter_lines()), 5)
                assert replay["event"] == "payment"
                assert int(replay["id"]) > int(initial_id)

    asyncio.run(run())
