"""Defensive CSV loader that normalizes valid fleet/order rows and quarantines bad rows."""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from app.models import Driver, OrderRequest, SkippedRowAudit, Truck

logger = logging.getLogger(__name__)


def _parse_bool(raw: str, field_name: str) -> bool:
    cleaned = (raw or "").strip().lower()
    if cleaned == "true":
        return True
    if cleaned == "false":
        return False
    raise ValueError(f"invalid boolean for {field_name}: {raw!r}")


@dataclass
class FleetSeedData:
    """Validated starting fleet state plus audit trail of skipped dirty CSV rows."""

    drivers: list[Driver] = field(default_factory=list)
    trucks: list[Truck] = field(default_factory=list)
    skipped_rows: list[SkippedRowAudit] = field(default_factory=list)


def load_drivers_csv(path: Path) -> tuple[list[Driver], list[SkippedRowAudit]]:
    """Load and validate drivers.csv, skipping malformed or duplicate rows with warnings."""
    drivers: list[Driver] = []
    skipped: list[SkippedRowAudit] = []
    seen_ids: set[str] = set()

    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row_num, row in enumerate(reader, start=2):
            did = (row.get("driver_id") or "").strip()
            if did in seen_ids:
                reason = f"duplicate driver_id '{did}'"
                logger.warning("CSV_SKIP drivers.csv row=%d id=%s reason=%s", row_num, did, reason)
                skipped.append(SkippedRowAudit(source_file="drivers.csv", row_number=row_num, record_id=did, reason=reason))
                continue
            try:
                driver = Driver(
                    driver_id=did,
                    name=(row.get("name") or "").strip(),
                    licence_class=(row.get("licence_class") or "").strip().upper(),
                    hazmat_certified=_parse_bool(row.get("hazmat_certified", ""), "hazmat_certified"),
                    depot=(row.get("depot") or "").strip().upper(),
                    hours_driven_today=float((row.get("hours_driven_today") or "").strip()),
                    on_duty=_parse_bool(row.get("on_duty", ""), "on_duty"),
                    rating=float((row.get("rating") or "").strip()),
                )
            except (ValueError, ValidationError) as exc:
                reason = str(exc).splitlines()[0]
                logger.warning("CSV_SKIP drivers.csv row=%d id=%s reason=%s", row_num, did or "<blank>", reason)
                skipped.append(
                    SkippedRowAudit(source_file="drivers.csv", row_number=row_num, record_id=did or "<blank>", reason=reason)
                )
                continue

            seen_ids.add(driver.driver_id)
            drivers.append(driver)

    logger.info("CSV_LOAD drivers.csv valid=%d skipped=%d", len(drivers), len(skipped))
    return drivers, skipped


def load_trucks_csv(path: Path) -> tuple[list[Truck], list[SkippedRowAudit]]:
    """Load and validate trucks.csv, skipping malformed or duplicate rows with warnings."""
    trucks: list[Truck] = []
    skipped: list[SkippedRowAudit] = []
    seen_ids: set[str] = set()

    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row_num, row in enumerate(reader, start=2):
            tid = (row.get("truck_id") or "").strip()
            if tid in seen_ids:
                reason = f"duplicate truck_id '{tid}'"
                logger.warning("CSV_SKIP trucks.csv row=%d id=%s reason=%s", row_num, tid, reason)
                skipped.append(SkippedRowAudit(source_file="trucks.csv", row_number=row_num, record_id=tid, reason=reason))
                continue
            try:
                truck = Truck(
                    truck_id=tid,
                    type=(row.get("type") or "").strip().lower(),
                    capacity_kg=float((row.get("capacity_kg") or "").strip()),
                    capacity_m3=float((row.get("capacity_m3") or "").strip()),
                    gvw_kg=float((row.get("gvw_kg") or "").strip()),
                    refrigerated=_parse_bool(row.get("refrigerated", ""), "refrigerated"),
                    hazmat_approved=_parse_bool(row.get("hazmat_approved", ""), "hazmat_approved"),
                    depot=(row.get("depot") or "").strip().upper(),
                    status=(row.get("status") or "").strip().lower(),
                )
            except (ValueError, ValidationError) as exc:
                reason = str(exc).splitlines()[0]
                logger.warning("CSV_SKIP trucks.csv row=%d id=%s reason=%s", row_num, tid or "<blank>", reason)
                skipped.append(
                    SkippedRowAudit(source_file="trucks.csv", row_number=row_num, record_id=tid or "<blank>", reason=reason)
                )
                continue

            seen_ids.add(truck.truck_id)
            trucks.append(truck)

    logger.info("CSV_LOAD trucks.csv valid=%d skipped=%d", len(trucks), len(skipped))
    return trucks, skipped


def load_orders_csv(path: Path) -> tuple[list[OrderRequest], list[SkippedRowAudit]]:
    """Load and validate orders.csv, quarantining duplicate IDs and invalid dimensions."""
    orders: list[OrderRequest] = []
    skipped: list[SkippedRowAudit] = []
    seen_ids: set[str] = set()

    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row_num, row in enumerate(reader, start=2):
            oid = (row.get("order_id") or "").strip()
            if oid in seen_ids:
                reason = f"duplicate order_id '{oid}'"
                logger.warning("CSV_SKIP orders.csv row=%d id=%s reason=%s", row_num, oid, reason)
                skipped.append(SkippedRowAudit(source_file="orders.csv", row_number=row_num, record_id=oid, reason=reason))
                continue
            try:
                order = OrderRequest(
                    order_id=oid,
                    customer=(row.get("customer") or "").strip(),
                    pickup_lat=float((row.get("pickup_lat") or "").strip()),
                    pickup_lon=float((row.get("pickup_lon") or "").strip()),
                    drop_lat=float((row.get("drop_lat") or "").strip()),
                    drop_lon=float((row.get("drop_lon") or "").strip()),
                    weight_kg=float((row.get("weight_kg") or "").strip()),
                    volume_m3=float((row.get("volume_m3") or "").strip()),
                    temp_controlled=_parse_bool(row.get("temp_controlled", ""), "temp_controlled"),
                    hazmat=_parse_bool(row.get("hazmat", ""), "hazmat"),
                    priority=(row.get("priority") or "").strip().lower(),
                )
            except (ValueError, ValidationError) as exc:
                reason = str(exc).splitlines()[0]
                logger.warning("CSV_SKIP orders.csv row=%d id=%s reason=%s", row_num, oid or "<blank>", reason)
                skipped.append(
                    SkippedRowAudit(source_file="orders.csv", row_number=row_num, record_id=oid or "<blank>", reason=reason)
                )
                continue

            seen_ids.add(order.order_id)
            orders.append(order)

    logger.info("CSV_LOAD orders.csv valid=%d skipped=%d", len(orders), len(skipped))
    return orders, skipped


def load_seed_data(data_dir: Path) -> FleetSeedData:
    """Load fleet CSVs (drivers, trucks) and audit orders.csv on startup."""
    drivers, d_skip = load_drivers_csv(data_dir / "drivers.csv")
    trucks, t_skip = load_trucks_csv(data_dir / "trucks.csv")
    skipped = [*d_skip, *t_skip]

    orders_path = data_dir / "orders.csv"
    if orders_path.exists():
        _, o_skip = load_orders_csv(orders_path)
        skipped.extend(o_skip)

    return FleetSeedData(drivers=drivers, trucks=trucks, skipped_rows=skipped)
