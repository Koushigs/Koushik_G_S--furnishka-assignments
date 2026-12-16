# Order Routing API

A FastAPI + SQLite dispatch service that routes delivery orders across four Indian depots (`DEL`, `BOM`, `BLR`, `HYD`) to the optimal valid `(driver, truck)` pair, enforces all eight operational safety and capacity rules, prevents double-booking under concurrency, and returns structured diagnostics when an order cannot be routed.

---

## 1. Project Overview & Architecture

```text
order_routing_api/
├── app/
│   ├── __init__.py
│   ├── models.py       # Pydantic v2 schemas, depot coordinates & domain constants
│   ├── loader.py       # Defensive CSV parser & dirty-row quarantine audit
│   ├── routing.py      # Haversine math, 8 hard rules, scoring & failure diagnostics
│   ├── store.py        # asyncio.Lock + SQLite state store (idempotency, ACID mutations)
│   └── main.py         # FastAPI lifespan, app factory & REST endpoints
├── data/
│   ├── drivers.csv     # Starting fleet drivers (30 rows)
│   ├── trucks.csv      # Starting fleet trucks (32 rows)
│   └── orders.csv      # Sample order dataset (30 rows, with intentional traps)
├── tests/
│   ├── test_rules.py   # All 8 hard rules, scoring, tie-breaking & CSV audit tests
│   └── test_api.py     # API endpoints, idempotency, concurrency, batch, cancel, complete
├── requirements.txt
├── .gitignore
├── README.md
└── INTERVIEW_GUIDE.md  # Local interview prep (gitignored)
```

---

## 2. Prerequisites & Dependencies

- **Python 3.11+** (tested on Python 3.11.9)
- Libraries in `requirements.txt`:
  - `fastapi>=0.115.0,<1.0` — Async REST framework with automatic OpenAPI/Swagger docs and dependency/lifespan management.
  - `uvicorn[standard]>=0.30.0` — High-performance ASGI server for running FastAPI in development and production.
  - `pydantic>=2.0,<3.0` — Strict runtime schema validation for request payloads, numeric bounds, enums, and CSV normalization.
  - `pytest>=8.0.0` — Automated unit and integration test runner.
  - `httpx>=0.27.0` — Async/sync HTTP client used by FastAPI's `TestClient` and concurrent `asyncio.gather` tests.

---

## 3. Setup & Virtual Environment Instructions

From inside `order_routing_api/`:

### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Windows (Command Prompt / CMD)
```cmd
python -m venv .venv
.venv\Scripts\activate.bat
pip install -r requirements.txt
```

### Linux / macOS
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

---

## 4. How to Run the Service

Start the FastAPI server (auto-seeds `order_routing.db` from `data/*.csv` on first launch):

```bash
uvicorn app.main:app --reload
```

- Interactive Swagger UI: `http://127.0.0.1:8000/docs`
- ReDoc: `http://127.0.0.1:8000/redoc`

---

## 5. How to Run Tests

```bash
pytest -v
```

---

## 6. API Reference & `curl` Examples

### `GET /health`
Check service status, live driver/truck availability, active assignments, and CSV audit count:
```bash
curl -s http://127.0.0.1:8000/health
```
Example response (`200 OK`):
```json
{
  "status": "ok",
  "drivers_total": 30,
  "drivers_available": 28,
  "trucks_total": 32,
  "trucks_available": 30,
  "active_assignments": 0,
  "csv_quarantined_rows": 2
}
```

### `GET /drivers` and `GET /trucks`
List all fleet assets or filter to currently available ones (`?available_only=true`):
```bash
curl -s "http://127.0.0.1:8000/drivers?available_only=true"
curl -s "http://127.0.0.1:8000/trucks?available_only=true"
```

### `POST /orders/route` — Route One Order
```bash
curl -s -X POST http://127.0.0.1:8000/orders/route \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "O0004",
    "customer": "Customer 10",
    "pickup_lat": 28.3951,
    "pickup_lon": 77.4211,
    "drop_lat": 28.6570,
    "drop_lon": 77.9122,
    "weight_kg": 943,
    "volume_m3": 5.4,
    "temp_controlled": false,
    "hazmat": false,
    "priority": "standard"
  }'
```
Success response (`201 Created`, or `200 OK` with `"idempotent_replay": true` on retry):
```json
{
  "order_id": "O0004",
  "customer": "Customer 10",
  "depot": "DEL",
  "driver_id": "D005",
  "driver_name": "Anil Reddy",
  "truck_id": "T003",
  "truck_type": "lcv",
  "depot_to_pickup_km": 31.96,
  "pickup_to_drop_km": 56.12,
  "total_distance_km": 88.09,
  "estimated_hours": 2.7,
  "score": 60.75,
  "reason": "Dispatched from DEL (32.0 km deadhead); right-sized lcv T003 (46% avg utilization); conserved scarce reefer/hazmat/HMV capacity; driver D005 (4.3★); 4.80h daily shift headroom remaining.",
  "priority": "standard",
  "status": "active",
  "request_fingerprint": "503e04fce89f025d98b87dae062f2544e0fb73b5a79c3fdc448f3129756c75d1",
  "created_at": "2026-12-15T18:16:44Z",
  "completed_at": null,
  "idempotent_replay": false
}
```

#### Unroutable Order Response (`409 Conflict`, never `500`)
```bash
curl -s -X POST http://127.0.0.1:8000/orders/route \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "O0027",
    "customer": "Customer 07",
    "pickup_lat": 19.07,
    "pickup_lon": 72.88,
    "drop_lat": 19.20,
    "drop_lon": 72.90,
    "weight_kg": 500,
    "volume_m3": 2.0,
    "temp_controlled": true,
    "hazmat": true,
    "priority": "express"
  }'
```
Response (`409 Conflict`):
```json
{
  "order_id": "O0027",
  "routed": false,
  "status": "unroutable",
  "message": "Order O0027 could not be routed; 1 hard rule(s) blocked assignment.",
  "nearest_depot": "BOM",
  "nearest_depot_distance_km": 0.71,
  "blocking_rules": [
    {
      "rule_number": 4,
      "rule_name": "hazmat_certification",
      "message": "Order carries hazmat, requiring both hazmat-approved truck (1 eligible) and hazmat-certified on-duty driver (0 eligible) at ['BOM'].",
      "failed_count": 13
    }
  ]
}
```

#### Bad Input Validation Response (`422 Unprocessable Content`)
```bash
curl -s -X POST http://127.0.0.1:8000/orders/route \
  -H "Content-Type: application/json" \
  -d '{"order_id": "BAD-1", "customer": "Test", "pickup_lat": 28.6, "pickup_lon": 77.2, "drop_lat": 28.7, "drop_lon": 77.3, "weight_kg": 0, "volume_m3": 1.0}'
```
Returns HTTP `422` with Pydantic field-level error details (`weight_kg` must be `> 0`).

### `POST /orders/route-batch`
```bash
curl -s -X POST http://127.0.0.1:8000/orders/route-batch \
  -H "Content-Type: application/json" \
  -d '{
    "orders": [
      {"order_id": "B1", "customer": "C1", "pickup_lat": 28.61, "pickup_lon": 77.21, "drop_lat": 28.70, "drop_lon": 77.25, "weight_kg": 300, "volume_m3": 1.5, "priority": "standard"},
      {"order_id": "B2", "customer": "C2", "pickup_lat": 28.62, "pickup_lon": 77.22, "drop_lat": 28.75, "drop_lon": 77.30, "weight_kg": 2500, "volume_m3": 14.0, "temp_controlled": true, "priority": "express"}
    ]
  }'
```

### `GET /assignments` and `GET /assignments/{order_id}`
```bash
curl -s http://127.0.0.1:8000/assignments
curl -s http://127.0.0.1:8000/assignments/O0004
```

### `DELETE /assignments/{order_id}` — Cancel Assignment
Frees both the assigned driver and truck back to `available`:
```bash
curl -s -X DELETE http://127.0.0.1:8000/assignments/O0004
```

### `POST /assignments/{order_id}/complete` — Complete Delivery
Releases the truck and adds `estimated_hours` to the driver's `hours_driven_today`:
```bash
curl -s -X POST http://127.0.0.1:8000/assignments/O0004/complete
```

---

## 7. Data Quality Audit & Assumptions

Inspecting `data/*.csv` revealed these deliberate traps and edge cases:

1. **`drivers.csv` (30 rows):**
   - `D001` (`DEL`) and `D002` (`BOM`) have `on_duty=false` (loaded into fleet table, excluded by Rule 1 and `?available_only=true`).
   - 6 drivers (`D007`, `D008`, `D012`, `D017`, `D023`, `D029`) start at `8.5` hours driven today, leaving only `0.5h` before the `9.0h` cap (equal to handling time alone).
   - `BOM` has **zero** `hazmat_certified` drivers on duty (`BLR=4`, `HYD=3`, `DEL=3`, `BOM=0`).
2. **`trucks.csv` (32 rows):**
   - `T004` (`DEL`, `lcv`) and `T011` (`BOM`, `lcv`) have `status=maintenance` (loaded into fleet table, excluded by Rule 1 and `?available_only=true`).
3. **`orders.csv` (30 rows — audited at startup):**
   - **Row 29 (`O0028`):** `weight_kg=0`, `volume_m3=0.0` -> quarantined by `loader.py` with `WARNING`.
   - **Row 31 (`O0001`):** Duplicate `order_id` (`DEL`, 300 kg) conflicting with row 2 (`BOM`, 2704 kg reefer) -> quarantined by `loader.py` with `WARNING`.
   - **Edge-case valid orders:** `O0020` (`39.7 m3` > max `38.0 m3`), `O0026` (`9000 kg` > max `7000 kg`), `O0027` (`BOM` `temp_controlled=true` + `hazmat=true` with 0 hazmat drivers at `BOM`), and `O0029` (`HYD -> DEL` `~1,254 km` = `~31.88h` > `9.0h`).

**Assumptions:**
- `data/drivers.csv` and `data/trucks.csv` define the initial fleet seed; `orders.csv` is audited at startup and not auto-dispatched until callers invoke `/orders/route` or `/orders/route-batch`.
- Cancelled orders (`DELETE /assignments/{order_id}`) may be re-submitted with the same `order_id` for re-routing.

---

## 8. Scoring Rule & Tie-Breaking Rationale

Every valid `(driver, truck)` pair at an eligible depot (`<= 100 km`) is scored from **0 to 100** (higher is better):

| Factor | Max Points | Formula / Logic | Why Dispatchers Want This |
|---|---:|---|---|
| **Right-sized capacity fit** | 35 | `35 * (0.5 * weight/cap_kg + 0.5 * vol/cap_m3)` | Prevents wasting a 7,000 kg `20ft` truck on a 200 kg parcel |
| **Deadhead proximity** | 25 | `25 * (1 - depot_to_pickup_km / 100)` | Minimizes empty fuel miles and shift burn |
| **Scarce resource conservation** | 20 | `20` minus penalties (`-8` unused reefer, `-6` unused hazmat truck, `-6` unused hazmat driver, `-4` unused HMV licence) | Keeps `reefer`, `hazmat`, and `HMV` assets available for orders that strictly require them |
| **Driver rating / priority** | 15 | `15 * (rating - 1) / 4` for `express`; `6 * (rating - 1) / 4` for `standard` | Routes `express` orders to top-rated drivers while reserving them when `standard` orders run |
| **Shift hours headroom** | 5 | `5 * remaining_hours_after_trip / 9` | Balances workload and leaves buffer for traffic delays |

**Deterministic tie-breaking:** `(-score, estimated_hours, excess_capacity_kg, driver_id, truck_id)`.

---

## 9. Real-World Design Decisions (Part C)

1. **Repeated calls (Idempotency):** Every order stores a SHA-256 `request_fingerprint`. Retrying `POST /orders/route` with an identical `order_id` and payload returns the existing assignment (`200 OK`, `idempotent_replay=true`) without double-booking. Reusing an `order_id` with different parameters returns `409 Conflict`.
2. **Concurrent requests (Race conditions):** Mutations run inside an `asyncio.Lock` paired with SQLite `BEGIN IMMEDIATE` transactions, guaranteeing two simultaneous callers can never claim the same truck or driver.
3. **Batch ordering:** `POST /orders/route-batch` sorts orders by `(priority == express DESC, temp_controlled + hazmat DESC, weight_kg DESC, original_index ASC)` before sequential assignment so urgent, specialized, and large loads receive scarce trucks before small standard parcels.
4. **Bad input:** Pydantic v2 rejects `weight_kg <= 0`, `volume_m3 <= 0`, `NaN`/`Inf`, invalid `priority`, out-of-range lat/lon, and missing fields with HTTP `422`. Valid payloads that violate routing rules return structured HTTP `409 Conflict` JSON listing every blocking rule.
5. **Untrusted CSVs:** `app/loader.py` parses every row defensively through Pydantic, skipping duplicates and invalid rows with structured `WARNING` logs and surfacing the count in `/health`.
6. **Service restarts:** State persists in SQLite (`order_routing.db` in WAL mode) rather than pure RAM, so active assignments, completed trips, and accumulated `hours_driven_today` survive restarts.

---

## 10. What I Would Do Next With More Time

- **Real road routing & traffic ETA:** Replace Haversine + 40 km/h constant speed with OSRM / Google Distance Matrix APIs and time-of-day speed profiles.
- **Multi-stop / Milk-run consolidation:** Support LTL batching of multiple small nearby orders into a single `lcv`/`14ft` truck using VRP (OR-Tools).
- **Database migrations & Postgres:** Move from SQLite to PostgreSQL (`SELECT ... FOR UPDATE SKIP LOCKED`) with Alembic migrations for multi-worker horizontal scaling.
- **Authentication & webhook notifications:** Add API key/JWT auth and emit webhook events on assignment creation, completion, and unroutable escalations.
