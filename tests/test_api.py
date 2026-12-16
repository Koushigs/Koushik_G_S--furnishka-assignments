"""API integration tests: endpoints, idempotency, concurrency, batching, cancel, complete, persistence."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _sample_order(**overrides) -> dict:
    base = {
        "order_id": "API-001",
        "customer": "Customer 01",
        "pickup_lat": 28.62,
        "pickup_lon": 77.21,
        "drop_lat": 28.70,
        "drop_lon": 77.30,
        "weight_kg": 400.0,
        "volume_m3": 2.0,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    base.update(overrides)
    return base


def test_health_and_fleet_filters(tmp_path: Path) -> None:
    app = create_app(data_dir=DATA_DIR, db_path=tmp_path / "test.db")
    with TestClient(app) as client:
        h = client.get("/health")
        assert h.status_code == 200
        body = h.json()
        assert body["status"] == "ok"
        assert body["drivers_total"] == 30
        assert body["drivers_available"] == 28  # D001, D002 off duty
        assert body["trucks_total"] == 32
        assert body["trucks_available"] == 30   # T004, T011 maintenance
        assert body["csv_quarantined_rows"] == 2

        assert len(client.get("/drivers").json()) == 30
        assert len(client.get("/drivers?available_only=true").json()) == 28
        assert len(client.get("/trucks").json()) == 32
        assert len(client.get("/trucks?available_only=true").json()) == 30


def test_route_idempotency_and_payload_conflict(tmp_path: Path) -> None:
    app = create_app(data_dir=DATA_DIR, db_path=tmp_path / "test.db")
    with TestClient(app) as client:
        order = _sample_order(order_id="IDEM-1")
        r1 = client.post("/orders/route", json=order)
        assert r1.status_code == 201
        d1 = r1.json()
        assert d1["idempotent_replay"] is False

        # Identical retry returns 200 and same driver/truck without double-booking
        r2 = client.post("/orders/route", json=order)
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["idempotent_replay"] is True
        assert d2["driver_id"] == d1["driver_id"]
        assert d2["truck_id"] == d1["truck_id"]
        assert len(client.get("/assignments").json()) == 1

        # Conflicting payload with same order_id returns 409
        changed = _sample_order(order_id="IDEM-1", weight_kg=600.0)
        r3 = client.post("/orders/route", json=changed)
        assert r3.status_code == 409


def test_concurrent_routing_prevents_double_booking(tmp_path: Path) -> None:
    app = create_app(data_dir=DATA_DIR, db_path=tmp_path / "test.db")

    async def _run_concurrent() -> list[httpx.Response]:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # Request 4 heavy 6500kg orders at DEL concurrently; DEL has only 1 20ft truck (T006)!
                reqs = [
                    client.post(
                        "/orders/route",
                        json=_sample_order(order_id=f"CONC-{i}", weight_kg=6500.0, volume_m3=32.0),
                    )
                    for i in range(4)
                ]
                return await asyncio.gather(*reqs)

    responses = asyncio.run(_run_concurrent())
    created = [r for r in responses if r.status_code == 201]
    blocked = [r for r in responses if r.status_code == 409]
    assert len(created) == 1
    assert len(blocked) == 3
    assert created[0].json()["truck_id"] == "T006"
    assert blocked[0].json()["routed"] is False


def test_batch_routing_prioritizes_express_and_constraints(tmp_path: Path) -> None:
    app = create_app(data_dir=DATA_DIR, db_path=tmp_path / "test.db")
    with TestClient(app) as client:
        batch = {
            "orders": [
                _sample_order(order_id="B-STD-SMALL", weight_kg=200.0, volume_m3=1.0, priority="standard"),
                _sample_order(order_id="B-EXP-REEFER", weight_kg=2500.0, volume_m3=15.0, temp_controlled=True, priority="express"),
                _sample_order(order_id="B-UNROUTABLE", weight_kg=9000.0, volume_m3=30.0, priority="standard"),
                _sample_order(order_id="B-EXP-HEAVY", weight_kg=6500.0, volume_m3=35.0, priority="express"),
            ]
        }
        resp = client.post("/orders/route-batch", json=batch)
        assert resp.status_code == 200
        body = resp.json()
        # Express heavy and express reefer go before standard small
        assert body["processing_order"][:2] == ["B-EXP-REEFER", "B-EXP-HEAVY"]
        assert body["routed_count"] == 3
        assert body["unroutable_count"] == 1
        assert body["unroutable"][0]["order_id"] == "B-UNROUTABLE"


def test_bad_input_returns_422_and_unroutable_returns_structured_409(tmp_path: Path) -> None:
    app = create_app(data_dir=DATA_DIR, db_path=tmp_path / "test.db")
    with TestClient(app) as client:
        # Bad inputs -> 422
        assert client.post("/orders/route", json=_sample_order(weight_kg=0)).status_code == 422
        assert client.post("/orders/route", json=_sample_order(priority="urgent")).status_code == 422
        assert client.post("/orders/route", json=_sample_order(pickup_lat=120.0)).status_code == 422

        # Unroutable BOM reefer+hazmat (O0027) -> structured 409 (not 500)
        o27 = _sample_order(
            order_id="O0027",
            pickup_lat=19.07,
            pickup_lon=72.88,
            drop_lat=19.20,
            drop_lon=72.90,
            weight_kg=500.0,
            volume_m3=2.0,
            temp_controlled=True,
            hazmat=True,
            priority="express",
        )
        r = client.post("/orders/route", json=o27)
        assert r.status_code == 409
        body = r.json()
        assert body["routed"] is False
        assert any(rule["rule_number"] == 4 for rule in body["blocking_rules"])


def test_cancel_flow_releases_driver_and_truck(tmp_path: Path) -> None:
    app = create_app(data_dir=DATA_DIR, db_path=tmp_path / "test.db")
    with TestClient(app) as client:
        # Consume the sole DEL 20ft truck (T006)
        r1 = client.post("/orders/route", json=_sample_order(order_id="C-1", weight_kg=6500.0, volume_m3=32.0))
        assert r1.status_code == 201
        assigned_driver = r1.json()["driver_id"]
        assert r1.json()["truck_id"] == "T006"

        # Second 6500 kg order at DEL must fail while T006 is busy
        r2 = client.post("/orders/route", json=_sample_order(order_id="C-2", weight_kg=6500.0, volume_m3=32.0))
        assert r2.status_code == 409

        # Cancel C-1 -> frees driver & T006
        del_resp = client.delete("/assignments/C-1")
        assert del_resp.status_code == 200
        assert del_resp.json()["released_truck_id"] == "T006"
        assert del_resp.json()["released_driver_id"] == assigned_driver

        # Now C-2 succeeds with T006!
        r3 = client.post("/orders/route", json=_sample_order(order_id="C-2", weight_kg=6500.0, volume_m3=32.0))
        assert r3.status_code == 201
        assert r3.json()["truck_id"] == "T006"


def test_complete_flow_frees_truck_and_adds_driver_hours_and_persists(tmp_path: Path) -> None:
    db_file = tmp_path / "persist.db"
    app = create_app(data_dir=DATA_DIR, db_path=db_file)
    with TestClient(app) as client:
        # Route a ~3.0h trip at BLR (12.9716, 77.5946 -> ~100 km drop)
        r1 = client.post(
            "/orders/route",
            json=_sample_order(
                order_id="CMP-1",
                pickup_lat=12.9716,
                pickup_lon=77.5946,
                drop_lat=13.8716,
                drop_lon=77.5946,  # ~100 km north -> 100/40 + 0.5 = 3.0h
                weight_kg=6500.0,
                volume_m3=32.0,
            ),
        )
        assert r1.status_code == 201
        d_id = r1.json()["driver_id"]
        est_hours = r1.json()["estimated_hours"]

        comp = client.post("/assignments/CMP-1/complete")
        assert comp.status_code == 200
        cdata = comp.json()
        assert cdata["released_truck_id"] == "T022"
        assert cdata["driver_hours_after"] == pytest.approx(cdata["driver_hours_before"] + est_hours, abs=0.01)

    # Restart simulation: new FastAPI instance pointing to the same SQLite DB retains completed assignment & hours
    app2 = create_app(data_dir=DATA_DIR, db_path=db_file)
    with TestClient(app2) as client2:
        got = client2.get("/assignments/CMP-1")
        assert got.status_code == 200
        assert got.json()["status"] == "completed"
        drivers = {d["driver_id"]: d for d in client2.get("/drivers").json()}
        assert drivers[d_id]["hours_driven_today"] == pytest.approx(cdata["driver_hours_after"], abs=0.01)
        assert drivers[d_id]["assigned_order_id"] is None

        # Now run a 2nd long 6500kg ~6.5h trip from BLR: if the winning HMV driver now exceeds 9h,
        # they are blocked and either another HMV driver is chosen or the order fails Rule 7.
        r_long = client2.post(
            "/orders/route",
            json=_sample_order(
                order_id="CMP-2",
                pickup_lat=12.9716,
                pickup_lon=77.5946,
                drop_lat=15.30,
                drop_lon=77.5946,  # ~259 km -> ~6.98h
                weight_kg=6500.0,
                volume_m3=32.0,
            ),
        )
        if r_long.status_code == 201:
            assert r_long.json()["driver_id"] != d_id or (
                drivers[d_id]["hours_driven_today"] + r_long.json()["estimated_hours"] <= 9.0
            )
