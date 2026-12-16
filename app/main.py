"""FastAPI entrypoint for the Order Routing API."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from app.models import (
    Assignment,
    BatchRouteRequest,
    BatchRouteResponse,
    CancelResponse,
    CompleteResponse,
    Driver,
    HealthResponse,
    OrderRequest,
    Truck,
)
from app.store import (
    AssignmentStateError,
    FleetStore,
    OrderNotFoundError,
    UnroutableOrderError,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_DB_PATH = PROJECT_ROOT / "order_routing.db"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


def create_app(
    data_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> FastAPI:
    """Create a configured FastAPI instance backed by SQLite FleetStore."""
    resolved_data = Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
    resolved_db = Path(db_path) if db_path is not None else DEFAULT_DB_PATH

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        store = FleetStore(data_dir=resolved_data, db_path=resolved_db)
        fastapi_app.state.store = store
        try:
            yield
        finally:
            store.close()

    fastapi_app = FastAPI(
        title="Order Routing API",
        description="Assigns delivery orders to the optimal valid (driver, truck) pair across 4 depots.",
        version="1.0.0",
        lifespan=lifespan,
    )

    def _get_store(request: Request) -> FleetStore:
        return request.app.state.store

    @fastapi_app.get("/health", response_model=HealthResponse, tags=["System"])
    async def health(request: Request) -> HealthResponse:
        return await _get_store(request).get_health()

    @fastapi_app.get("/drivers", response_model=list[Driver], tags=["Fleet"])
    async def list_drivers(
        request: Request,
        available_only: bool = Query(False, description="Filter to on-duty, unassigned drivers."),
    ) -> list[Driver]:
        return await _get_store(request).list_drivers(available_only=available_only)

    @fastapi_app.get("/trucks", response_model=list[Truck], tags=["Fleet"])
    async def list_trucks(
        request: Request,
        available_only: bool = Query(False, description="Filter to available, unassigned trucks."),
    ) -> list[Truck]:
        return await _get_store(request).list_trucks(available_only=available_only)

    @fastapi_app.post(
        "/orders/route",
        response_model=Assignment,
        status_code=status.HTTP_201_CREATED,
        tags=["Routing"],
    )
    async def route_single_order(request: Request, order: OrderRequest) -> JSONResponse:
        try:
            assignment, is_replay = await _get_store(request).route_single(order)
        except UnroutableOrderError as exc:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content=exc.response.model_dump(mode="json"),
            )
        except AssignmentStateError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        code = status.HTTP_200_OK if is_replay else status.HTTP_201_CREATED
        return JSONResponse(status_code=code, content=assignment.model_dump(mode="json"))

    @fastapi_app.post("/orders/route-batch", response_model=BatchRouteResponse, tags=["Routing"])
    async def route_batch_orders(request: Request, payload: BatchRouteRequest) -> BatchRouteResponse:
        return await _get_store(request).route_batch(payload.orders)

    @fastapi_app.get("/assignments", response_model=list[Assignment], tags=["Assignments"])
    async def list_assignments(
        request: Request,
        assignment_status: Literal["active", "completed", "cancelled"] | None = Query(
            None, alias="status", description="Optional assignment status filter."
        ),
    ) -> list[Assignment]:
        return await _get_store(request).list_assignments(status=assignment_status)

    @fastapi_app.get("/assignments/{order_id}", response_model=Assignment, tags=["Assignments"])
    async def get_assignment(request: Request, order_id: str) -> Assignment:
        try:
            return await _get_store(request).get_assignment(order_id)
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    @fastapi_app.delete("/assignments/{order_id}", response_model=CancelResponse, tags=["Assignments"])
    async def cancel_assignment(request: Request, order_id: str) -> CancelResponse:
        try:
            return await _get_store(request).cancel_assignment(order_id)
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except AssignmentStateError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @fastapi_app.post(
        "/assignments/{order_id}/complete",
        response_model=CompleteResponse,
        tags=["Assignments"],
    )
    async def complete_assignment(request: Request, order_id: str) -> CompleteResponse:
        try:
            return await _get_store(request).complete_assignment(order_id)
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except AssignmentStateError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return fastapi_app


app = create_app()
