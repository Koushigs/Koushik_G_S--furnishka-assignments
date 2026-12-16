"""Core routing engine: Haversine math, 8 hard constraints, scoring, and diagnostics."""

from __future__ import annotations

import math
from dataclasses import dataclass

from app.models import (
    AVERAGE_SPEED_KMH,
    DEPOT_COORDS,
    HANDLING_HOURS,
    HMV_GVW_THRESHOLD_KG,
    MAX_DAILY_DRIVING_HOURS,
    MAX_DEPOT_PICKUP_KM,
    DepotCode,
    Driver,
    OrderRequest,
    RuleFailure,
    Truck,
    UnroutableOrderResponse,
)

EARTH_RADIUS_KM = 6371.0


@dataclass(frozen=True)
class CandidateScore:
    """Evaluated valid (driver, truck) candidate with transparent score breakdown."""

    depot: DepotCode
    driver: Driver
    truck: Truck
    depot_to_pickup_km: float
    pickup_to_drop_km: float
    total_distance_km: float
    estimated_hours: float
    score: float
    excess_capacity_kg: float
    reason: str


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute straight-line Haversine distance in km (Earth radius = 6,371 km)."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = math.sin(d_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_KM * math.asin(math.sqrt(min(1.0, a)))


def estimate_trip_hours(depot_to_pickup_km: float, pickup_to_drop_km: float) -> float:
    """Estimate total driver trip hours: (total_km / 40.0) + 0.5h handling."""
    return ((depot_to_pickup_km + pickup_to_drop_km) / AVERAGE_SPEED_KMH) + HANDLING_HOURS


def score_candidate(
    order: OrderRequest,
    depot: DepotCode,
    driver: Driver,
    truck: Truck,
    depot_to_pickup_km: float,
    pickup_to_drop_km: float,
    estimated_hours: float,
) -> CandidateScore:
    """Score a valid (driver, truck) pair on a 0..100 scale (higher is better).

    Weights:
      - Right-sized capacity fit (35 pts): average of weight and volume utilization.
      - Deadhead proximity (25 pts): closer depot-to-pickup minimizes empty miles.
      - Scarce capability conservation (20 pts): penalizes wasting reefer, hazmat, or HMV.
      - Driver rating / priority match (15 pts): express orders strongly prefer top-rated drivers.
      - Driver hours headroom (5 pts): preserves remaining shift buffer.
    """
    weight_util = order.weight_kg / truck.capacity_kg
    volume_util = order.volume_m3 / truck.capacity_m3
    fit_score = 35.0 * (0.5 * weight_util + 0.5 * volume_util)

    proximity_score = 25.0 * max(0.0, 1.0 - (depot_to_pickup_km / MAX_DEPOT_PICKUP_KM))

    conservation_score = 20.0
    wasted_resources: list[str] = []
    if truck.refrigerated and not order.temp_controlled:
        conservation_score -= 8.0
        wasted_resources.append("reefer")
    if truck.hazmat_approved and not order.hazmat:
        conservation_score -= 6.0
        wasted_resources.append("hazmat truck")
    if driver.hazmat_certified and not order.hazmat:
        conservation_score -= 6.0
        wasted_resources.append("hazmat driver")
    if driver.licence_class == "HMV" and truck.gvw_kg <= HMV_GVW_THRESHOLD_KG:
        conservation_score -= 4.0
        wasted_resources.append("HMV licence")
    conservation_score = max(0.0, conservation_score)

    rating_norm = (driver.rating - 1.0) / 4.0
    rating_weight = 15.0 if order.priority == "express" else 6.0
    rating_score = rating_weight * rating_norm

    remaining_after = MAX_DAILY_DRIVING_HOURS - (driver.hours_driven_today + estimated_hours)
    headroom_score = 5.0 * max(0.0, remaining_after / MAX_DAILY_DRIVING_HOURS)

    total_score = round(fit_score + proximity_score + conservation_score + rating_score + headroom_score, 2)
    avg_util_pct = round(50.0 * (weight_util + volume_util))

    conservation_note = (
        "conserved scarce reefer/hazmat/HMV capacity"
        if not wasted_resources
        else f"minor resource trade-off ({', '.join(wasted_resources)})"
    )
    priority_note = (
        f"express priority matched top-rated driver {driver.driver_id} ({driver.rating:.1f}★)"
        if order.priority == "express"
        else f"driver {driver.driver_id} ({driver.rating:.1f}★)"
    )
    reason = (
        f"Dispatched from {depot} ({depot_to_pickup_km:.1f} km deadhead); "
        f"right-sized {truck.type} {truck.truck_id} ({avg_util_pct}% avg utilization); "
        f"{conservation_note}; {priority_note}; "
        f"{remaining_after:.2f}h daily shift headroom remaining."
    )

    return CandidateScore(
        depot=depot,
        driver=driver,
        truck=truck,
        depot_to_pickup_km=round(depot_to_pickup_km, 2),
        pickup_to_drop_km=round(pickup_to_drop_km, 2),
        total_distance_km=round(depot_to_pickup_km + pickup_to_drop_km, 2),
        estimated_hours=round(estimated_hours, 2),
        score=total_score,
        excess_capacity_kg=round(truck.capacity_kg - order.weight_kg, 2),
        reason=reason,
    )


def route_order(
    order: OrderRequest,
    drivers: list[Driver],
    trucks: list[Truck],
) -> CandidateScore | UnroutableOrderResponse:
    """Evaluate all 8 hard rules and pick the optimal (driver, truck) pair or explain blocks."""
    pickup_to_drop_km = haversine_km(order.pickup_lat, order.pickup_lon, order.drop_lat, order.drop_lon)

    depot_distances: list[tuple[DepotCode, float]] = sorted(
        (
            (depot, haversine_km(lat, lon, order.pickup_lat, order.pickup_lon))
            for depot, (lat, lon) in DEPOT_COORDS.items()
        ),
        key=lambda item: item[1],
    )
    nearest_depot, nearest_dist = depot_distances[0]

    eligible_depots = [(d, dist) for d, dist in depot_distances if dist <= MAX_DEPOT_PICKUP_KM]
    candidates: list[CandidateScore] = []

    for depot, depot_to_pickup_km in eligible_depots:
        est_hours = estimate_trip_hours(depot_to_pickup_km, pickup_to_drop_km)
        depot_trucks = [t for t in trucks if t.depot == depot]
        depot_drivers = [d for d in drivers if d.depot == depot]

        valid_trucks: list[Truck] = []
        for truck in depot_trucks:
            if not truck.is_available:
                continue
            if truck.capacity_kg < order.weight_kg or truck.capacity_m3 < order.volume_m3:
                continue
            if order.temp_controlled and not truck.refrigerated:
                continue
            if order.hazmat and not truck.hazmat_approved:
                continue
            valid_trucks.append(truck)

        if not valid_trucks:
            continue

        for truck in valid_trucks:
            for driver in depot_drivers:
                if not driver.is_available:
                    continue
                if order.hazmat and not driver.hazmat_certified:
                    continue
                if truck.gvw_kg > HMV_GVW_THRESHOLD_KG and driver.licence_class != "HMV":
                    continue
                if driver.hours_driven_today + est_hours > MAX_DAILY_DRIVING_HOURS:
                    continue

                candidates.append(
                    score_candidate(
                        order=order,
                        depot=depot,
                        driver=driver,
                        truck=truck,
                        depot_to_pickup_km=depot_to_pickup_km,
                        pickup_to_drop_km=pickup_to_drop_km,
                        estimated_hours=est_hours,
                    )
                )

    if candidates:
        candidates.sort(
            key=lambda c: (
                -c.score,
                c.estimated_hours,
                c.excess_capacity_kg,
                c.driver.driver_id,
                c.truck.truck_id,
            )
        )
        return candidates[0]

    # Build structured rule-failure diagnostics
    blocking_rules = _diagnose_failures(
        order=order,
        drivers=drivers,
        trucks=trucks,
        depot_distances=depot_distances,
        eligible_depots=eligible_depots,
        pickup_to_drop_km=pickup_to_drop_km,
    )
    return UnroutableOrderResponse(
        order_id=order.order_id,
        message=f"Order {order.order_id} could not be routed; {len(blocking_rules)} hard rule(s) blocked assignment.",
        nearest_depot=nearest_depot,
        nearest_depot_distance_km=round(nearest_dist, 2),
        blocking_rules=blocking_rules,
    )


def _diagnose_failures(
    order: OrderRequest,
    drivers: list[Driver],
    trucks: list[Truck],
    depot_distances: list[tuple[DepotCode, float]],
    eligible_depots: list[tuple[DepotCode, float]],
    pickup_to_drop_km: float,
) -> list[RuleFailure]:
    failures: list[RuleFailure] = []

    if not eligible_depots:
        nearest_depot, nearest_dist = depot_distances[0]
        failures.append(
            RuleFailure(
                rule_number=8,
                rule_name="depot_pickup_radius",
                message=(
                    f"Pickup is {nearest_dist:.1f} km from nearest depot ({nearest_depot}), "
                    f"exceeding the {MAX_DEPOT_PICKUP_KM:.0f} km maximum radius."
                ),
                failed_count=len(depot_distances),
            )
        )
        return failures

    eligible_depot_codes = {d for d, _ in eligible_depots}
    scoped_trucks = [t for t in trucks if t.depot in eligible_depot_codes]
    scoped_drivers = [d for d in drivers if d.depot in eligible_depot_codes]
    depot_dist_map = dict(eligible_depots)

    # Rule 1: Availability (and Rule 6 if trucks exist at eligible depot but drivers are at another depot)
    avail_trucks = [t for t in scoped_trucks if t.is_available]
    avail_drivers = [d for d in scoped_drivers if d.is_available]
    unavail_trucks = len(scoped_trucks) - len(avail_trucks)
    unavail_drivers = len(scoped_drivers) - len(avail_drivers)
    if not avail_trucks or not avail_drivers:
        if avail_trucks and not avail_drivers and any(d.is_available for d in drivers):
            other_depots = sorted({d.depot for d in drivers if d.is_available})
            failures.append(
                RuleFailure(
                    rule_number=6,
                    rule_name="same_depot",
                    message=(
                        f"Available truck(s) exist at {sorted(eligible_depot_codes)}, "
                        f"but no available driver is stationed at the same depot "
                        f"(available drivers are at {other_depots})."
                    ),
                    failed_count=len(avail_trucks),
                )
            )
            return failures

        failures.append(
            RuleFailure(
                rule_number=1,
                rule_name="availability",
                message=(
                    f"No available driver/truck pair at eligible depot(s) {sorted(eligible_depot_codes)}: "
                    f"{len(avail_trucks)}/{len(scoped_trucks)} trucks available, "
                    f"{len(avail_drivers)}/{len(scoped_drivers)} drivers available."
                ),
                failed_count=unavail_trucks + unavail_drivers,
            )
        )
        return failures

    # Rule 2: Capacity
    cap_trucks = [t for t in avail_trucks if t.capacity_kg >= order.weight_kg and t.capacity_m3 >= order.volume_m3]
    if not cap_trucks:
        max_kg = max(t.capacity_kg for t in avail_trucks)
        max_m3 = max(t.capacity_m3 for t in avail_trucks)
        failures.append(
            RuleFailure(
                rule_number=2,
                rule_name="truck_capacity",
                message=(
                    f"Order ({order.weight_kg} kg, {order.volume_m3} m3) exceeds available truck capacities "
                    f"at {sorted(eligible_depot_codes)} (max available: {max_kg:.0f} kg, {max_m3:.1f} m3)."
                ),
                failed_count=len(avail_trucks),
            )
        )

    # Rule 3: Refrigeration
    temp_trucks = [t for t in (cap_trucks or avail_trucks) if (not order.temp_controlled or t.refrigerated)]
    if order.temp_controlled and not temp_trucks:
        failures.append(
            RuleFailure(
                rule_number=3,
                rule_name="temperature_control",
                message=(
                    f"Order requires refrigerated transport, but no capacity-valid available truck "
                    f"at {sorted(eligible_depot_codes)} is refrigerated."
                ),
                failed_count=len(cap_trucks or avail_trucks),
            )
        )

    # Rule 4: Hazmat (truck + driver)
    haz_trucks = [t for t in (temp_trucks or avail_trucks) if (not order.hazmat or t.hazmat_approved)]
    haz_drivers = [d for d in avail_drivers if (not order.hazmat or d.hazmat_certified)]
    if order.hazmat and (not haz_trucks or not haz_drivers):
        failures.append(
            RuleFailure(
                rule_number=4,
                rule_name="hazmat_certification",
                message=(
                    f"Order carries hazmat, requiring both hazmat-approved truck ({len(haz_trucks)} eligible) "
                    f"and hazmat-certified on-duty driver ({len(haz_drivers)} eligible) at {sorted(eligible_depot_codes)}."
                ),
                failed_count=(len(avail_trucks) - len(haz_trucks)) + (len(avail_drivers) - len(haz_drivers)),
            )
        )

    # Rule 5 & 6: HMV licence + same depot on remaining truck/driver candidates
    candidate_trucks = [
        t for t in avail_trucks
        if t.capacity_kg >= order.weight_kg
        and t.capacity_m3 >= order.volume_m3
        and (not order.temp_controlled or t.refrigerated)
        and (not order.hazmat or t.hazmat_approved)
    ]
    if candidate_trucks:
        hmv_pairs = []
        hmv_blocked = 0
        hours_blocked = 0
        same_depot_pairs = 0
        for t in candidate_trucks:
            est_hours = estimate_trip_hours(depot_dist_map[t.depot], pickup_to_drop_km)
            for d in avail_drivers:
                if d.depot != t.depot:
                    continue
                if order.hazmat and not d.hazmat_certified:
                    continue
                same_depot_pairs += 1
                if t.gvw_kg > HMV_GVW_THRESHOLD_KG and d.licence_class != "HMV":
                    hmv_blocked += 1
                    continue
                hmv_pairs.append((d, t, est_hours))
                if d.hours_driven_today + est_hours > MAX_DAILY_DRIVING_HOURS:
                    hours_blocked += 1

        if same_depot_pairs == 0 and not failures:
            failures.append(
                RuleFailure(
                    rule_number=6,
                    rule_name="same_depot",
                    message=(
                        f"No eligible available driver is stationed at the same depot as a qualifying truck "
                        f"in {sorted(eligible_depot_codes)}."
                    ),
                )
            )
        if same_depot_pairs > 0 and not hmv_pairs:
            failures.append(
                RuleFailure(
                    rule_number=5,
                    rule_name="hmv_licence",
                    message=(
                        f"Qualifying truck(s) exceed {HMV_GVW_THRESHOLD_KG:.0f} kg GVW and require an HMV driver, "
                        f"but {hmv_blocked} same-depot driver(s) only hold LMV."
                    ),
                    failed_count=hmv_blocked,
                )
            )
        if hmv_pairs and hours_blocked == len(hmv_pairs):
            min_est = min(eh for _, _, eh in hmv_pairs)
            min_used = min(d.hours_driven_today for d, _, _ in hmv_pairs)
            failures.append(
                RuleFailure(
                    rule_number=7,
                    rule_name="daily_hours_limit",
                    message=(
                        f"Trip requires at least {min_est:.2f}h ({pickup_to_drop_km:.1f} km delivery), "
                        f"which exceeds the {MAX_DAILY_DRIVING_HOURS:.1f}h daily limit for all {len(hmv_pairs)} "
                        f"qualifying driver-truck pair(s) (lowest hours_driven_today={min_used:.1f}h)."
                    ),
                    failed_count=hours_blocked,
                )
            )

    if not failures:
        failures.append(
            RuleFailure(
                rule_number=0,
                rule_name="no_combined_match",
                message=(
                    "Individual rules pass on separate assets, but no single (driver, truck) pair at the same "
                    f"eligible depot satisfies all constraints simultaneously."
                ),
            )
        )
    return failures
