"""Thread/async-safe SQLite-backed fleet state and assignment store."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.loader import load_seed_data
from app.models import (
    Assignment,
    BatchOrderFailure,
    BatchRouteResponse,
    CancelResponse,
    CompleteResponse,
    Driver,
    HealthResponse,
    OrderRequest,
    SkippedRowAudit,
    Truck,
    UnroutableOrderResponse,
)
from app.routing import CandidateScore, route_order

logger = logging.getLogger(__name__)


class OrderNotFoundError(Exception):
    """Raised when an assignment does not exist."""


class AssignmentStateError(Exception):
    """Raised when an assignment transition or idempotency check conflicts with state."""


class UnroutableOrderError(Exception):
    """Raised when an order fails one or more hard routing rules."""

    def __init__(self, response: UnroutableOrderResponse) -> None:
        super().__init__(response.message)
        self.response = response


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _order_fingerprint(order: OrderRequest) -> str:
    payload = json.dumps(order.model_dump(mode="json"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class FleetStore:
    """Concurrency-safe, SQLite-persisted store for drivers, trucks, and assignments."""

    def __init__(self, data_dir: Path, db_path: Path) -> None:
        self.data_dir = data_dir
        self.db_path = db_path
        self._lock = asyncio.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.skipped_rows: list[SkippedRowAudit] = []
        self._init_schema()
        self._seed_if_empty()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS drivers (
                    driver_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    licence_class TEXT NOT NULL,
                    hazmat_certified INTEGER NOT NULL,
                    depot TEXT NOT NULL,
                    hours_driven_today REAL NOT NULL,
                    on_duty INTEGER NOT NULL,
                    rating REAL NOT NULL,
                    assigned_order_id TEXT
                );

                CREATE TABLE IF NOT EXISTS trucks (
                    truck_id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    capacity_kg REAL NOT NULL,
                    capacity_m3 REAL NOT NULL,
                    gvw_kg REAL NOT NULL,
                    refrigerated INTEGER NOT NULL,
                    hazmat_approved INTEGER NOT NULL,
                    depot TEXT NOT NULL,
                    status TEXT NOT NULL,
                    assigned_order_id TEXT
                );

                CREATE TABLE IF NOT EXISTS assignments (
                    order_id TEXT PRIMARY KEY,
                    customer TEXT NOT NULL,
                    depot TEXT NOT NULL,
                    driver_id TEXT NOT NULL,
                    driver_name TEXT NOT NULL,
                    truck_id TEXT NOT NULL,
                    truck_type TEXT NOT NULL,
                    depot_to_pickup_km REAL NOT NULL,
                    pickup_to_drop_km REAL NOT NULL,
                    total_distance_km REAL NOT NULL,
                    estimated_hours REAL NOT NULL,
                    score REAL NOT NULL,
                    reason TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    status TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS csv_audit (
                    source_file TEXT NOT NULL,
                    row_number INTEGER NOT NULL,
                    record_id TEXT NOT NULL,
                    reason TEXT NOT NULL
                );
                """
            )

    def _seed_if_empty(self) -> None:
        driver_count = self._conn.execute("SELECT COUNT(*) FROM drivers").fetchone()[0]
        truck_count = self._conn.execute("SELECT COUNT(*) FROM trucks").fetchone()[0]

        if driver_count > 0 and truck_count > 0:
            audit_rows = self._conn.execute(
                "SELECT source_file, row_number, record_id, reason FROM csv_audit"
            ).fetchall()
            self.skipped_rows = [SkippedRowAudit(**dict(row)) for row in audit_rows]
            logger.info(
                "STORE loaded existing SQLite state drivers=%d trucks=%d db=%s",
                driver_count,
                truck_count,
                self.db_path,
            )
            return

        seed = load_seed_data(self.data_dir)
        self.skipped_rows = seed.skipped_rows

        with self._conn:
            for d in seed.drivers:
                self._conn.execute(
                    """
                    INSERT INTO drivers (
                        driver_id, name, licence_class, hazmat_certified, depot,
                        hours_driven_today, on_duty, rating, assigned_order_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        d.driver_id,
                        d.name,
                        d.licence_class,
                        int(d.hazmat_certified),
                        d.depot,
                        d.hours_driven_today,
                        int(d.on_duty),
                        d.rating,
                        d.assigned_order_id,
                    ),
                )
            for t in seed.trucks:
                self._conn.execute(
                    """
                    INSERT INTO trucks (
                        truck_id, type, capacity_kg, capacity_m3, gvw_kg,
                        refrigerated, hazmat_approved, depot, status, assigned_order_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        t.truck_id,
                        t.type,
                        t.capacity_kg,
                        t.capacity_m3,
                        t.gvw_kg,
                        int(t.refrigerated),
                        int(t.hazmat_approved),
                        t.depot,
                        t.status,
                        t.assigned_order_id,
                    ),
                )
            self._conn.execute("DELETE FROM csv_audit")
            for item in seed.skipped_rows:
                self._conn.execute(
                    "INSERT INTO csv_audit (source_file, row_number, record_id, reason) VALUES (?, ?, ?, ?)",
                    (item.source_file, item.row_number, item.record_id, item.reason),
                )

        logger.info(
            "STORE seeded SQLite from CSVs drivers=%d trucks=%d skipped=%d db=%s",
            len(seed.drivers),
            len(seed.trucks),
            len(seed.skipped_rows),
            self.db_path,
        )

    def _read_drivers(self) -> list[Driver]:
        rows = self._conn.execute("SELECT * FROM drivers ORDER BY driver_id").fetchall()
        return [
            Driver(
                driver_id=r["driver_id"],
                name=r["name"],
                licence_class=r["licence_class"],
                hazmat_certified=bool(r["hazmat_certified"]),
                depot=r["depot"],
                hours_driven_today=float(r["hours_driven_today"]),
                on_duty=bool(r["on_duty"]),
                rating=float(r["rating"]),
                assigned_order_id=r["assigned_order_id"],
            )
            for r in rows
        ]

    def _read_trucks(self) -> list[Truck]:
        rows = self._conn.execute("SELECT * FROM trucks ORDER BY truck_id").fetchall()
        return [
            Truck(
                truck_id=r["truck_id"],
                type=r["type"],
                capacity_kg=float(r["capacity_kg"]),
                capacity_m3=float(r["capacity_m3"]),
                gvw_kg=float(r["gvw_kg"]),
                refrigerated=bool(r["refrigerated"]),
                hazmat_approved=bool(r["hazmat_approved"]),
                depot=r["depot"],
                status=r["status"],
                assigned_order_id=r["assigned_order_id"],
            )
            for r in rows
        ]

    def _row_to_assignment(self, row: sqlite3.Row, idempotent_replay: bool = False) -> Assignment:
        data = dict(row)
        data["idempotent_replay"] = idempotent_replay
        return Assignment(**data)

    async def get_health(self) -> HealthResponse:
        async with self._lock:
            drivers = self._read_drivers()
            trucks = self._read_trucks()
            active_count = self._conn.execute(
                "SELECT COUNT(*) FROM assignments WHERE status = 'active'"
            ).fetchone()[0]
            return HealthResponse(
                status="ok",
                drivers_total=len(drivers),
                drivers_available=sum(1 for d in drivers if d.is_available),
                trucks_total=len(trucks),
                trucks_available=sum(1 for t in trucks if t.is_available),
                active_assignments=int(active_count),
                csv_quarantined_rows=len(self.skipped_rows),
            )

    async def list_drivers(self, available_only: bool = False) -> list[Driver]:
        async with self._lock:
            drivers = self._read_drivers()
            return [d for d in drivers if d.is_available] if available_only else drivers

    async def list_trucks(self, available_only: bool = False) -> list[Truck]:
        async with self._lock:
            trucks = self._read_trucks()
            return [t for t in trucks if t.is_available] if available_only else trucks

    async def list_assignments(self, status: str | None = None) -> list[Assignment]:
        async with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM assignments WHERE status = ? ORDER BY created_at DESC, order_id ASC",
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM assignments ORDER BY created_at DESC, order_id ASC"
                ).fetchall()
            return [self._row_to_assignment(r) for r in rows]

    async def get_assignment(self, order_id: str) -> Assignment:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise OrderNotFoundError(f"Assignment '{order_id}' not found")
            return self._row_to_assignment(row)

    def _route_single_locked(self, order: OrderRequest) -> tuple[Assignment, bool]:
        """Core routing mutation executed while holding self._lock."""
        fingerprint = _order_fingerprint(order)
        existing = self._conn.execute(
            "SELECT * FROM assignments WHERE order_id = ?", (order.order_id,)
        ).fetchone()
        if existing is not None and existing["status"] != "cancelled":
            if existing["request_fingerprint"] != fingerprint:
                raise AssignmentStateError(
                    f"Order '{order.order_id}' already exists with different order parameters."
                )
            return self._row_to_assignment(existing, idempotent_replay=True), True

        drivers = self._read_drivers()
        trucks = self._read_trucks()
        result = route_order(order, drivers=drivers, trucks=trucks)
        if isinstance(result, UnroutableOrderResponse):
            raise UnroutableOrderError(result)

        match: CandidateScore = result
        now = _now_iso()
        assignment = Assignment(
            order_id=order.order_id,
            customer=order.customer,
            depot=match.depot,
            driver_id=match.driver.driver_id,
            driver_name=match.driver.name,
            truck_id=match.truck.truck_id,
            truck_type=match.truck.type,
            depot_to_pickup_km=match.depot_to_pickup_km,
            pickup_to_drop_km=match.pickup_to_drop_km,
            total_distance_km=match.total_distance_km,
            estimated_hours=match.estimated_hours,
            score=match.score,
            reason=match.reason,
            priority=order.priority,
            status="active",
            request_fingerprint=fingerprint,
            created_at=now,
            completed_at=None,
            idempotent_replay=False,
        )

        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                "UPDATE drivers SET assigned_order_id = ? WHERE driver_id = ?",
                (assignment.order_id, assignment.driver_id),
            )
            self._conn.execute(
                "UPDATE trucks SET status = 'assigned', assigned_order_id = ? WHERE truck_id = ?",
                (assignment.order_id, assignment.truck_id),
            )
            self._conn.execute(
                """
                INSERT OR REPLACE INTO assignments (
                    order_id, customer, depot, driver_id, driver_name, truck_id, truck_type,
                    depot_to_pickup_km, pickup_to_drop_km, total_distance_km, estimated_hours,
                    score, reason, priority, status, request_fingerprint, created_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    assignment.order_id,
                    assignment.customer,
                    assignment.depot,
                    assignment.driver_id,
                    assignment.driver_name,
                    assignment.truck_id,
                    assignment.truck_type,
                    assignment.depot_to_pickup_km,
                    assignment.pickup_to_drop_km,
                    assignment.total_distance_km,
                    assignment.estimated_hours,
                    assignment.score,
                    assignment.reason,
                    assignment.priority,
                    assignment.status,
                    assignment.request_fingerprint,
                    assignment.created_at,
                    assignment.completed_at,
                ),
            )

        logger.info(
            "ROUTE_SUCCESS order=%s depot=%s driver=%s truck=%s score=%.2f hrs=%.2f",
            assignment.order_id,
            assignment.depot,
            assignment.driver_id,
            assignment.truck_id,
            assignment.score,
            assignment.estimated_hours,
        )
        return assignment, False

    async def route_single(self, order: OrderRequest) -> tuple[Assignment, bool]:
        async with self._lock:
            return self._route_single_locked(order)

    async def route_batch(self, orders: list[OrderRequest]) -> BatchRouteResponse:
        """Sort orders by priority, scarce constraints, and weight before routing sequentially."""
        indexed = list(enumerate(orders))
        indexed.sort(
            key=lambda pair: (
                0 if pair[1].priority == "express" else 1,
                -(int(pair[1].temp_controlled) + int(pair[1].hazmat)),
                -pair[1].weight_kg,
                pair[0],
            )
        )
        ordered = [item[1] for item in indexed]
        processing_order = [o.order_id for o in ordered]

        routed: list[Assignment] = []
        unroutable: list[BatchOrderFailure] = []

        async with self._lock:
            for order in ordered:
                try:
                    assignment, _ = self._route_single_locked(order)
                    routed.append(assignment)
                except UnroutableOrderError as exc:
                    unroutable.append(
                        BatchOrderFailure(
                            order_id=order.order_id,
                            status="unroutable",
                            error=exc.response,
                        )
                    )
                except AssignmentStateError as exc:
                    unroutable.append(
                        BatchOrderFailure(
                            order_id=order.order_id,
                            status="conflict",
                            error={"message": str(exc)},
                        )
                    )

        return BatchRouteResponse(
            total_received=len(orders),
            routed_count=len(routed),
            unroutable_count=len(unroutable),
            processing_order=processing_order,
            routed=routed,
            unroutable=unroutable,
        )

    async def cancel_assignment(self, order_id: str) -> CancelResponse:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise OrderNotFoundError(f"Assignment '{order_id}' not found")
            if row["status"] != "active":
                raise AssignmentStateError(
                    f"Cannot cancel assignment '{order_id}' with status '{row['status']}'."
                )

            driver_id = row["driver_id"]
            truck_id = row["truck_id"]
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    "UPDATE drivers SET assigned_order_id = NULL WHERE driver_id = ?",
                    (driver_id,),
                )
                self._conn.execute(
                    "UPDATE trucks SET status = 'available', assigned_order_id = NULL WHERE truck_id = ?",
                    (truck_id,),
                )
                self._conn.execute(
                    "UPDATE assignments SET status = 'cancelled' WHERE order_id = ?",
                    (order_id,),
                )

            logger.info("CANCEL order=%s driver=%s truck=%s", order_id, driver_id, truck_id)
            return CancelResponse(
                order_id=order_id,
                status="cancelled",
                released_driver_id=driver_id,
                released_truck_id=truck_id,
                message=f"Assignment {order_id} cancelled; driver {driver_id} and truck {truck_id} released.",
            )

    async def complete_assignment(self, order_id: str) -> CompleteResponse:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE order_id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise OrderNotFoundError(f"Assignment '{order_id}' not found")
            if row["status"] != "active":
                raise AssignmentStateError(
                    f"Cannot complete assignment '{order_id}' with status '{row['status']}'."
                )

            driver_id = row["driver_id"]
            truck_id = row["truck_id"]
            trip_hours = float(row["estimated_hours"])

            driver_row = self._conn.execute(
                "SELECT hours_driven_today FROM drivers WHERE driver_id = ?", (driver_id,)
            ).fetchone()
            hours_before = float(driver_row["hours_driven_today"])
            hours_after = round(hours_before + trip_hours, 2)
            completed_at = _now_iso()

            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    "UPDATE drivers SET hours_driven_today = ?, assigned_order_id = NULL WHERE driver_id = ?",
                    (hours_after, driver_id),
                )
                self._conn.execute(
                    "UPDATE trucks SET status = 'available', assigned_order_id = NULL WHERE truck_id = ?",
                    (truck_id,),
                )
                self._conn.execute(
                    "UPDATE assignments SET status = 'completed', completed_at = ? WHERE order_id = ?",
                    (completed_at, order_id),
                )

            logger.info(
                "COMPLETE order=%s driver=%s hours=%.2f->%.2f truck=%s",
                order_id,
                driver_id,
                hours_before,
                hours_after,
                truck_id,
            )
            return CompleteResponse(
                order_id=order_id,
                status="completed",
                driver_id=driver_id,
                driver_hours_before=hours_before,
                driver_hours_after=hours_after,
                released_truck_id=truck_id,
                completed_at=completed_at,
            )
