# ARCHITECTURE.md

## Scheduler Framework: Greedy Weighted-Cost Simulation

### Why this approach?

The problem is fundamentally a **constraint-satisfaction + multi-objective optimisation** problem with discrete choices (which stations to charge at) and shared resources (chargers).

I chose a **greedy event-driven simulation with a weighted cost function** for these reasons:

| Property | This approach | Why it matters |
|----------|--------------|----------------|
| Hard constraints always enforced | Yes — invalid plans are enumerated out before scoring | Correctness is non-negotiable |
| Weights are one value in one place | Yes — `Weights` dataclass + JSON field | The spec says weights will change frequently |
| New soft rule = one new function | Yes — just add a function and a weight key | The spec says new rules will keep arriving |
| Scales to more buses/stations | Yes — O(n * 2^s) where n=buses, s=stations per leg; s stays small | Route topology limits s in practice |
| Deterministic output | Yes — same input → same output | Debuggable, testable |

**What I chose not to do and why:**

- **ILP / MILP solvers** (PuLP, OR-Tools): powerful but opaque. Adding a new rule means re-expressing it as a linear constraint, which is non-trivial and unfamiliar to most engineers. The spec asks for easy rule addition.
- **Genetic / metaheuristic algorithms**: non-deterministic, hard to explain, hard to debug. Good for very large search spaces; overkill for 20 buses and 4 stations.
- **Constraint Programming** (CP-SAT): excellent, but heavyweight dependency and steep learning curve for adding rules.

The greedy simulation makes trade-offs visible and controllable: every cost contribution is a named function, and every weight is a named field.

---

## Data Structure Design

### Schema overview (`scenario_X.json`)

```json
{
  "id": "scenario_1",
  "name": "...",
  "description": "...",
  "route": {
    "segments": [
      { "from": "Bengaluru", "to": "A", "distance_km": 100 }
    ],
    "scheduling_stations": ["A", "B", "C", "D"],
    "chargers_per_station": { "A": 1, "B": 1, "C": 1, "D": 1 }
  },
  "physics": {
    "battery_range_km": 240,
    "charging_duration_min": 25,
    "speed_kmh": 60
  },
  "weights": {
    "individual": 1.0,
    "operator": 1.0,
    "overall": 1.0
  },
  "buses": [
    { "id": "bus-BK-01", "operator": "kpn", "direction": "BK", "departure": "19:00" }
  ]
}
```

### Design decisions

**Route as a list of segments (not a fixed enum)**
The route topology lives in data. Adding a stop, changing a distance, or adding a second route entirely requires a data change, not a code change.

**`chargers_per_station` as a dict (not a scalar)**
Each station can have a different charger count. Upgrading a station from 1 to 2 chargers = one JSON field change.

**`scheduling_stations` as an explicit list**
Endpoint stations (Bengaluru, Kochi) are defined in segments but excluded from scheduling. This handles shared stations across routes (a station could appear on multiple routes) without code changes.

**`physics` block is separate from the route**
Different vehicle types can have different battery ranges or charging times. A future heterogeneous fleet only needs a `physics` field per bus, not a scheduler rewrite.

**`weights` per scenario (not global)**
Each scenario can model a different operational regime. Field teams can tune weights per deployment context.

---

## Anticipated future changes and how the design handles them

### 1. More charging stations added to the route
**How:** Add entries to `segments`, `scheduling_stations`, and `chargers_per_station` in the JSON.
**Code change needed:** None. The engine enumerates valid plans from the route definition dynamically.

### 2. More chargers at an existing station (e.g. station B gets 2 chargers)
**How:** Change `"B": 1` to `"B": 2` in `chargers_per_station`.
**Code change needed:** None. `StationQueue` initialises one slot per charger count.

### 3. New operator added
**How:** Add buses with the new operator name in the scenario JSON.
**Code change needed:** None. Operator is a string field; the engine groups by string value.

### 4. Different battery range or charging time per bus type (heterogeneous fleet)
**How:** Move `physics` from scenario level to per-bus level in the JSON. Add a parser step that reads `bus.physics` with fallback to scenario-level physics.
**Code change needed:** Minimal — one dict lookup in the loader, no algorithm change.

### 5. New soft rule (e.g. time-of-day electricity tariff)
**How:** Add a cost function in `scheduler.py`, add a weight key to the `Weights` dataclass, add the penalty to the one cost line in `score_plan()`, add the weight value to the JSON.
**Code change needed:** One new function + one new line. Zero engine restructuring.

### 6. Priority buses that must never wait
**How:** Add `"priority": true` to bus JSON. In `score_plan()`, add a guard: if `bus.priority` and `wait > 0`, return infinite cost for that plan.
**Code change needed:** One new hard-rule guard.

### 7. Multiple independent routes sharing stations
**How:** Each route has its own scenario file with its own segments list. A shared station coordinator can be layered on top of `StationQueue` with no changes to the per-bus scheduling logic.
**Code change needed:** Coordinator wrapper, engine unchanged.

### 8. Driver shift constraints (bus must arrive before shift end)
**How:** Add `"must_arrive_by": "23:00"` to bus JSON. Add a hard-rule check in `valid_charging_plans()` that filters plans whose simulated arrival exceeds that time.
**Code change needed:** One new filter in plan enumeration.

### 9. Changing segment distances (roadworks, reroutes)
**How:** Edit `distance_km` in the relevant segment in the JSON.
**Code change needed:** None.

### 10. Growing to 200+ buses
**How:** The greedy simulation is O(n × 2^s). With 4 stations per direction, s ≤ 4 and 2^4 = 16 plans per bus — fast regardless of bus count. For very large fleets, a beam search or annealing pass can replace the greedy step without touching data structures.
**Code change needed:** Algorithmic improvement in `run_scheduler()` only.

---

## How to change a weight

```json
// scenarios/scenario_4.json
"weights": {
  "individual": 1.0,
  "operator": 2.0,   // ← change this
  "overall": 1.0
}
```

Reload the app. The change propagates through the entire cost function automatically.

---

## How to add a new soft rule (with code example)

**Example: penalise charging between 22:00–06:00 (night surcharge)**

```python
# scheduler.py

# 1. Add the penalty function
def night_surcharge_penalty(charging_stops: list[ChargingStop]) -> float:
    """Penalise charging during night hours (22:00–06:00)."""
    penalty = 0.0
    for cs in charging_stops:
        hour = int(cs.charge_start_min // 60) % 24
        if hour >= 22 or hour < 6:
            penalty += cs.wait_min + 25  # full charge window penalised
    return penalty

# 2. Add a field to Weights
@dataclass
class Weights:
    individual: float = 1.0
    operator:   float = 1.0
    overall:    float = 1.0
    night:      float = 0.0  # ← add this (0 = disabled by default)

# 3. Add it to the cost line in score_plan()
cost = (weights.individual * ind
      + weights.operator   * op
      + weights.overall    * ov
      + weights.night      * night_surcharge_penalty(charging_stops))  # ← add this
```

Then in the scenario JSON:
```json
"weights": { "individual": 1.0, "operator": 1.0, "overall": 1.0, "night": 1.5 }
```

---

## Assumptions made

1. **Speed is uniform and constant.** The spec says "same speed, no traffic." I used 60 km/h as the default (configurable per scenario via `speed_kmh`).

2. **Charging always fills to full in exactly 25 minutes.** Partial charging is not modelled.

3. **Buses are processed in departure order.** Earlier buses claim charger slots first. This is the fairest default; priority rules can override it.

4. **A bus's charging plan is committed greedily.** The scheduler does not backtrack. This means globally optimal solutions aren't guaranteed, but the schedule is always valid and defensible.

5. **Operator penalty is the standard deviation of wait times across the operator's fleet.** "Operator fleet runs smoothly" = low variance in wait experience.

6. **Endpoints (Bengaluru, Kochi) always fully charge departing buses.** No scheduling needed there — the spec states this explicitly.

7. **Direction "BK" = Bengaluru→Kochi, "KB" = Kochi→Bengaluru.** Buses in opposite directions share chargers at intermediate stations — this is correctly handled because the route is symmetric and stations are identified by name, not direction.
