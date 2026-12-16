"""Strict Pydantic v2 schemas and domain constants for the Order Routing API."""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

DepotCode = Literal["DEL", "BOM", "BLR", "HYD"]
Priority = Literal["express", "standard"]
LicenceClass = Literal["LMV", "HMV"]
TruckType = Literal["mini", "lcv", "14ft", "20ft", "reefer", "reefer_hv"]
TruckStatus = Literal["available", "assigned", "maintenance"]
AssignmentStatus = Literal["active", "completed", "cancelled"]

DEPOT_COORDS: dict[DepotCode, tuple[float, float]] = {
    "DEL": (28.6139, 77.2090),
    "BOM": (19.0760, 72.8777),
    "BLR": (12.9716, 77.5946),
    "HYD": (17.3850, 78.4867),
}

MAX_DAILY_DRIVING_HOURS = 9.0
AVERAGE_SPEED_KMH = 40.0
HANDLING_HOURS = 0.5
MAX_DEPOT_PICKUP_KM = 100.0
HMV_GVW_THRESHOLD_KG = 7500.0


def _validate_finite(value: float, field_name: str) -> float:
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite number")
    return value


class Driver(BaseModel):
    """Current state of a fleet driver."""

    model_config = ConfigDict(extra="forbid")

    driver_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    licence_class: LicenceClass
    hazmat_certified: bool
    depot: DepotCode
    hours_driven_today: float = Field(..., ge=0.0, le=24.0)
    on_duty: bool
    rating: float = Field(..., ge=1.0, le=5.0)
    assigned_order_id: str | None = None

    @property
    def is_available(self) -> bool:
        return self.on_duty and self.assigned_order_id is None


class Truck(BaseModel):
    """Current state of a fleet truck."""

    model_config = ConfigDict(extra="forbid")

    truck_id: str = Field(..., min_length=1)
    type: TruckType
    capacity_kg: float = Field(..., gt=0.0)
    capacity_m3: float = Field(..., gt=0.0)
    gvw_kg: float = Field(..., gt=0.0)
    refrigerated: bool
    hazmat_approved: bool
    depot: DepotCode
    status: TruckStatus
    assigned_order_id: str | None = None

    @property
    def is_available(self) -> bool:
        return self.status == "available" and self.assigned_order_id is None


class OrderRequest(BaseModel):
    """Incoming order routing payload."""

    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(..., min_length=1, max_length=64)
    customer: str = Field(..., min_length=1, max_length=128)
    pickup_lat: float = Field(..., ge=-90.0, le=90.0)
    pickup_lon: float = Field(..., ge=-180.0, le=180.0)
    drop_lat: float = Field(..., ge=-90.0, le=90.0)
    drop_lon: float = Field(..., ge=-180.0, le=180.0)
    weight_kg: float = Field(..., gt=0.0)
    volume_m3: float = Field(..., gt=0.0)
    temp_controlled: bool = False
    hazmat: bool = False
    priority: Priority = "standard"

    @field_validator("order_id", "customer")
    @classmethod
    def strip_non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped

    @field_validator("pickup_lat", "pickup_lon", "drop_lat", "drop_lon", "weight_kg", "volume_m3")
    @classmethod
    def check_finite(cls, value: float, info) -> float:
        return _validate_finite(value, info.field_name)


class BatchRouteRequest(BaseModel):
    """Batch routing request payload."""

    model_config = ConfigDict(extra="forbid")

    orders: list[OrderRequest] = Field(..., min_length=1)


class RuleFailure(BaseModel):
    """Structured diagnostic explaining why a hard routing rule blocked an order."""

    rule_number: int
    rule_name: str
    message: str
    failed_count: int | None = None


class Assignment(BaseModel):
    """Persisted or returned order-to-driver+truck assignment."""

    order_id: str
    customer: str
    depot: DepotCode
    driver_id: str
    driver_name: str
    truck_id: str
    truck_type: TruckType
    depot_to_pickup_km: float
    pickup_to_drop_km: float
    total_distance_km: float
    estimated_hours: float
    score: float
    reason: str
    priority: Priority
    status: AssignmentStatus
    request_fingerprint: str
    created_at: str
    completed_at: str | None = None
    idempotent_replay: bool = False


class UnroutableOrderResponse(BaseModel):
    """Structured non-500 response when no valid driver + truck pair exists."""

    order_id: str
    routed: Literal[False] = False
    status: Literal["unroutable"] = "unroutable"
    message: str
    nearest_depot: DepotCode
    nearest_depot_distance_km: float
    blocking_rules: list[RuleFailure]


class BatchOrderFailure(BaseModel):
    """Unroutable or conflicted order entry inside a batch response."""

    order_id: str
    status: str
    error: UnroutableOrderResponse | dict[str, str]


class BatchRouteResponse(BaseModel):
    """Summary and per-order results for POST /orders/route-batch."""

    total_received: int
    routed_count: int
    unroutable_count: int
    processing_order: list[str]
    routed: list[Assignment]
    unroutable: list[BatchOrderFailure]


class CancelResponse(BaseModel):
    """Response for DELETE /assignments/{order_id}."""

    order_id: str
    status: Literal["cancelled"]
    released_driver_id: str
    released_truck_id: str
    message: str


class CompleteResponse(BaseModel):
    """Response for POST /assignments/{order_id}/complete."""

    order_id: str
    status: Literal["completed"]
    driver_id: str
    driver_hours_before: float
    driver_hours_after: float
    released_truck_id: str
    completed_at: str


class SkippedRowAudit(BaseModel):
    """Record of a dirty CSV row quarantined during startup load."""

    source_file: str
    row_number: int
    record_id: str
    reason: str


class HealthResponse(BaseModel):
    """Service health and fleet availability overview."""

    status: Literal["ok"]
    drivers_total: int
    drivers_available: int
    trucks_total: int
    trucks_available: int
    active_assignments: int
    csv_quarantined_rows: int
