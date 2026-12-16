"""Unit tests for all 8 hard routing rules, scoring, tie-breaking, and defensive CSV loading."""

from __future__ import annotations

from pathlib import Path

from app.loader import load_seed_data
from app.models import DEPOT_COORDS, Driver, OrderRequest, Truck, UnroutableOrderResponse
from app.routing import CandidateScore, estimate_trip_hours, haversine_km, route_order

DEL_LAT, DEL_LON = DEPOT_COORDS["DEL"]
BOM_LAT, BOM_LON = DEPOT_COORDS["BOM"]


def _driver(**overrides) -> Driver:
    base = {
        "driver_id": "D1",
        "name": "Ravi Kumar",
        "licence_class": "LMV",
        "hazmat_certified": False,
        "depot": "DEL",
        "hours_driven_today": 0.0,
        "on_duty": True,
        "rating": 4.2,
        "assigned_order_id": None,
    }
    base.update(overrides)
    return Driver(**base)


def _truck(**overrides) -> Truck:
    base = {
        "truck_id": "T1",
        "type": "lcv",
        "capacity_kg": 2000.0,
        "capacity_m3": 12.0,
        "gvw_kg": 4500.0,
        "refrigerated": False,
        "hazmat_approved": False,
        "depot": "DEL",
        "status": "available",
        "assigned_order_id": None,
    }
    base.update(overrides)
    return Truck(**base)


def _order(**overrides) -> OrderRequest:
    base = {
        "order_id": "ORD-1",
        "customer": "Customer 01",
        "pickup_lat": DEL_LAT + 0.02,
        "pickup_lon": DEL_LON + 0.02,
        "drop_lat": DEL_LAT + 0.10,
        "drop_lon": DEL_LON + 0.10,
        "weight_kg": 500.0,
        "volume_m3": 3.0,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    base.update(overrides)
    return OrderRequest(**base)


def test_haversine_and_hours_formula() -> None:
    hyd_del = haversine_km(*DEPOT_COORDS["HYD"], *DEPOT_COORDS["DEL"])
    assert 1245.0 < hyd_del < 1265.0
    assert estimate_trip_hours(20.0, 60.0) == 2.5  # (80 / 40) + 0.5


def test_rule_1_availability_blocks_off_duty_maintenance_and_assigned() -> None:
    order = _order()
    res = route_order(
        order,
        drivers=[_driver(on_duty=False), _driver(driver_id="D2", assigned_order_id="ORD-X")],
        trucks=[_truck(status="maintenance"), _truck(truck_id="T2", status="assigned", assigned_order_id="ORD-X")],
    )
    assert isinstance(res, UnroutableOrderResponse)
    assert res.blocking_rules[0].rule_number == 1


def test_rule_2_capacity_kg_and_m3() -> None:
    order_heavy = _order(weight_kg=2500.0, volume_m3=5.0)
    res1 = route_order(order_heavy, drivers=[_driver()], trucks=[_truck(capacity_kg=2000.0)])
    assert isinstance(res1, UnroutableOrderResponse)
    assert any(r.rule_number == 2 for r in res1.blocking_rules)

    order_bulky = _order(weight_kg=500.0, volume_m3=15.0)
    res2 = route_order(order_bulky, drivers=[_driver()], trucks=[_truck(capacity_m3=12.0)])
    assert isinstance(res2, UnroutableOrderResponse)
    assert any(r.rule_number == 2 for r in res2.blocking_rules)


def test_rule_3_temp_controlled_requires_refrigerated() -> None:
    order = _order(temp_controlled=True)
    blocked = route_order(order, drivers=[_driver()], trucks=[_truck(refrigerated=False)])
    assert isinstance(blocked, UnroutableOrderResponse)
    assert any(r.rule_number == 3 for r in blocked.blocking_rules)

    ok = route_order(
        order,
        drivers=[_driver()],
        trucks=[_truck(type="reefer", capacity_kg=3000, capacity_m3=18, gvw_kg=7400, refrigerated=True)],
    )
    assert isinstance(ok, CandidateScore)


def test_rule_4_hazmat_requires_both_truck_and_driver() -> None:
    order = _order(hazmat=True)
    no_driver = route_order(
        order,
        drivers=[_driver(hazmat_certified=False)],
        trucks=[_truck(type="14ft", capacity_kg=4000, capacity_m3=22, gvw_kg=7000, hazmat_approved=True)],
    )
    assert isinstance(no_driver, UnroutableOrderResponse)
    assert any(r.rule_number == 4 for r in no_driver.blocking_rules)

    no_truck = route_order(order, drivers=[_driver(hazmat_certified=True)], trucks=[_truck(hazmat_approved=False)])
    assert isinstance(no_truck, UnroutableOrderResponse)
    assert any(r.rule_number == 4 for r in no_truck.blocking_rules)

    ok = route_order(
        order,
        drivers=[_driver(hazmat_certified=True)],
        trucks=[_truck(type="14ft", capacity_kg=4000, capacity_m3=22, gvw_kg=7000, hazmat_approved=True)],
    )
    assert isinstance(ok, CandidateScore)


def test_rule_5_gvw_above_7500_requires_hmv() -> None:
    order = _order(weight_kg=5000.0, volume_m3=20.0)
    heavy_truck = _truck(type="20ft", capacity_kg=7000.0, capacity_m3=38.0, gvw_kg=12000.0, hazmat_approved=True)

    blocked = route_order(order, drivers=[_driver(licence_class="LMV")], trucks=[heavy_truck])
    assert isinstance(blocked, UnroutableOrderResponse)
    assert any(r.rule_number == 5 for r in blocked.blocking_rules)

    ok = route_order(order, drivers=[_driver(licence_class="HMV")], trucks=[heavy_truck])
    assert isinstance(ok, CandidateScore)


def test_rule_6_same_depot_enforced() -> None:
    order = _order()
    blocked = route_order(order, drivers=[_driver(depot="BOM")], trucks=[_truck(depot="DEL")])
    assert isinstance(blocked, UnroutableOrderResponse)
    assert any(r.rule_number == 6 for r in blocked.blocking_rules)


def test_rule_7_daily_hours_limit_9h() -> None:
    order = _order()
    # Trip near DEL is ~12-15 km -> ~0.85h. With 8.5h driven, 8.5 + 0.85 > 9.0.
    blocked = route_order(order, drivers=[_driver(hours_driven_today=8.5)], trucks=[_truck()])
    assert isinstance(blocked, UnroutableOrderResponse)
    assert any(r.rule_number == 7 for r in blocked.blocking_rules)


def test_rule_8_pickup_radius_100km() -> None:
    # Mid-India coordinate far from all 4 depots (~400+ km away)
    far_order = _order(pickup_lat=23.2599, pickup_lon=77.4126, drop_lat=23.30, drop_lon=77.45)
    blocked = route_order(far_order, drivers=[_driver()], trucks=[_truck()])
    assert isinstance(blocked, UnroutableOrderResponse)
    assert blocked.blocking_rules[0].rule_number == 8


def test_scoring_prefers_right_sized_non_specialized_and_express_top_driver() -> None:
    small_std = _order(weight_kg=400.0, volume_m3=2.0, priority="standard")
    mini = _truck(truck_id="T_MINI", type="mini", capacity_kg=750, capacity_m3=4.0, gvw_kg=1800)
    big = _truck(
        truck_id="T_20FT",
        type="20ft",
        capacity_kg=7000,
        capacity_m3=38.0,
        gvw_kg=12000,
        hazmat_approved=True,
    )
    reefer = _truck(
        truck_id="T_REEFER",
        type="reefer",
        capacity_kg=3000,
        capacity_m3=18.0,
        gvw_kg=7400,
        refrigerated=True,
    )
    d_plain = _driver(driver_id="D_PLAIN", licence_class="LMV", hazmat_certified=False, rating=4.2)
    d_haz = _driver(driver_id="D_HAZ", licence_class="HMV", hazmat_certified=True, rating=4.3)
    d_top = _driver(driver_id="D_TOP", licence_class="LMV", hazmat_certified=False, rating=4.9)

    chosen_std = route_order(small_std, drivers=[d_plain, d_haz], trucks=[big, reefer, mini])
    assert isinstance(chosen_std, CandidateScore)
    assert chosen_std.truck.truck_id == "T_MINI"
    assert chosen_std.driver.driver_id == "D_PLAIN"

    express_order = _order(weight_kg=400.0, volume_m3=2.0, priority="express")
    chosen_exp = route_order(express_order, drivers=[d_plain, d_top], trucks=[mini])
    assert isinstance(chosen_exp, CandidateScore)
    assert chosen_exp.driver.driver_id == "D_TOP"


def test_csv_loader_quarantines_dirty_rows() -> None:
    data_dir = Path(__file__).resolve().parent.parent / "data"
    seed = load_seed_data(data_dir)
    assert len(seed.drivers) == 30
    assert len(seed.trucks) == 32
    # orders.csv has O0028 (zero weight/volume) and duplicate O0001
    skipped_ids = {(s.source_file, s.record_id) for s in seed.skipped_rows}
    assert ("orders.csv", "O0028") in skipped_ids
    assert ("orders.csv", "O0001") in skipped_ids
