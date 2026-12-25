"""Real HTTP load simulation; default 200 orders, 100 riders, five-second location pings."""

import argparse
import asyncio
import hashlib
import hmac
import json
import math
import os
import statistics
import time
import uuid
from pathlib import Path

import httpx


async def simulate(args):
    started = time.monotonic()
    orders = {}
    assignments = {}
    finished = set()
    latencies = []
    errors = []
    stop = asyncio.Event()
    semaphore = asyncio.Semaphore(30)
    pending_deliveries = set()
    limits = httpx.Limits(max_connections=160, max_keepalive_connections=140)
    async with httpx.AsyncClient(base_url=args.url.rstrip("/"), timeout=30, limits=limits) as client:

        async def request(method, url, actor=None, **kwargs):
            headers = kwargs.pop("headers", {})
            if actor:
                headers["Authorization"] = "Bearer " + actor["token"]
            async with semaphore:
                response = await client.request(method, url, headers=headers, **kwargs)
            if response.status_code >= 400:
                raise RuntimeError(f"{method} {url}: {response.status_code} {response.text[:200]}")
            return response.json()

        pool = await request(
            "POST",
            "/api/eval/actors",
            headers={"X-Eval-Key": os.getenv("EVAL_API_KEY", "")},
            json={
                "riders": args.riders,
                "restaurants": 10,
                "customers": 20,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )

        async def create(i):
            customer = pool["customers"][i % len(pool["customers"])]
            restaurant = pool["restaurants"][i % len(pool["restaurants"])]
            order = await request(
                "POST",
                "/api/orders",
                customer,
                headers={"Idempotency-Key": str(uuid.uuid4())},
                json={
                    "restaurant_id": restaurant["id"],
                    "delivery_location": {"lat": 12.98, "lng": 77.60},
                    "items": [{"name": "Simulation bowl", "quantity": 1, "unit_price": 15000}],
                },
            )
            raw = json.dumps(
                {
                    "id": str(uuid.uuid4()),
                    "type": "payment.succeeded",
                    "data": {"order_id": order["id"], "amount": order["total"]},
                }
            ).encode()
            stamp = str(int(time.time()))
            sig = hmac.new(args.secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
            await request(
                "POST",
                "/api/payments/webhook",
                content=raw,
                headers={"X-Signature": f"t={stamp},v1={sig}", "Content-Type": "application/json"},
            )
            for status in ("ACCEPTED", "READY"):
                await request(
                    "POST", f"/api/orders/{order['id']}/status", restaurant, json={"status": status}
                )
            orders[order["id"]] = {"customer": customer, "ready": time.monotonic()}

        async def deliver(rider, order_id):
            await request("POST", f"/api/orders/{order_id}/status", rider, json={"status": "PICKED_UP"})
            await asyncio.sleep(args.delivery_seconds)
            await request("POST", f"/api/orders/{order_id}/status", rider, json={"status": "DELIVERED"})
            finished.add(order_id)

        async def rider_loop(rider, index):
            last_ping = 0
            try:
                while not stop.is_set():
                    if time.monotonic() - last_ping >= 5:
                        phase = time.monotonic() / 20 + index
                        await request(
                            "POST",
                            f"/api/riders/{rider['id']}/location",
                            rider,
                            json={
                                "lat": 12.9716 + math.sin(phase) * 0.003,
                                "lng": 77.5946 + math.cos(phase) * 0.003,
                            },
                        )
                        last_ping = time.monotonic()
                    offers = await request("GET", f"/api/riders/{rider['id']}/offers", rider)
                    for offer in offers["offers"]:
                        result = await request(
                            "POST", f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept", rider
                        )
                        oid = result["id"]
                        if oid in assignments and assignments[oid] != rider["id"]:
                            raise RuntimeError("Double assignment detected")
                        if oid not in assignments:
                            assignments[oid] = rider["id"]
                            if oid in orders:
                                latencies.append(time.monotonic() - orders[oid]["ready"])
                            task = asyncio.create_task(deliver(rider, oid))
                            pending_deliveries.add(task)
                    await asyncio.sleep(0.5)
            except Exception as exc:
                errors.append(str(exc))

        riders = [asyncio.create_task(rider_loop(r, i)) for i, r in enumerate(pool["riders"])]
        try:
            for offset in range(0, args.orders, 30):
                results = await asyncio.gather(
                    *(create(i) for i in range(offset, min(offset + 30, args.orders))), return_exceptions=True
                )
                errors.extend(str(r) for r in results if isinstance(r, BaseException))
            deadline = started + args.duration
            while len(finished) < args.orders and time.monotonic() < deadline and not errors:
                await asyncio.sleep(0.25)
        finally:
            stop.set()
            await asyncio.gather(*riders)
            if pending_deliveries:
                results = await asyncio.gather(*pending_deliveries, return_exceptions=True)
                errors.extend(str(r) for r in results if isinstance(r, BaseException))

        # Verify persisted assignment for every order through the customer API.
        async def verify(oid, info):
            state = await request("GET", f"/api/orders/{oid}", info["customer"])
            if state["rider_id"] != assignments.get(oid):
                errors.append("Persisted assignment mismatch: " + oid)

        await asyncio.gather(*(verify(oid, info) for oid, info in orders.items()))
    latencies.sort()
    result = {
        "requested_orders": args.orders,
        "created": len(orders),
        "riders": args.riders,
        "assigned": len(assignments),
        "delivered": len(finished),
        "errors": errors,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "assignment_latency_p50_seconds": round(statistics.median(latencies), 3) if latencies else None,
        "assignment_latency_p95_seconds": round(
            latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))], 3
        )
        if latencies
        else None,
    }
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    if errors or len(finished) != args.orders:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--duration", type=int, default=120)
    parser.add_argument("--delivery-seconds", type=float, default=8)
    parser.add_argument("--secret", default=os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test"))
    parser.add_argument("--output", default="simulation-result.json")
    asyncio.run(simulate(parser.parse_args()))
