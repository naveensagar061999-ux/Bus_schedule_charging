"""
scheduler.py — Core scheduling engine for the Bus Charging Scheduler.

Design philosophy:
  - All world knowledge (route, stations, physics) comes from the scenario data file.
  - Weights are a single dict; changing one weight = changing one value in one JSON file.
  - Adding a new soft rule = adding one function + one weight key. Zero engine rewrites.
  - The engine is a priority-queue simulation (event-driven). It scales to more buses,
    more stations, and more routes without architectural changes.

Algorithm: Greedy cost-minimising simulation
  For each bus we enumerate the set of valid charging plans (combinations of stations
  that satisfy the 240 km range constraint), score each plan with a weighted cost
  function, then assign the lowest-cost plan using a station-queue simulation so that
  hard constraints (1 bus per charger at a time) are always respected.

Cost function:
  cost = w_individual * individual_wait_penalty
       + w_operator   * operator_spread_penalty
       + w_overall    * total_network_time_penalty

  Each penalty is normalised so weights are comparable.
"""

from __future__ import annotations
import json
import itertools
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Data classes (pure value objects, no logic)
# ---------------------------------------------------------------------------

@dataclass
class Segment:
    from_stop: str
    to_stop: str
    distance_km: float


@dataclass
class Route:
    stops: list[str]           # ordered list of ALL stops including endpoints
    segments: list[Segment]
    scheduling_stations: list[str]   # subset that have chargers
    chargers_per_station: dict[str, int]

    def distance_between(self, a: str, b: str) -> float:
        """Cumulative km between two stops — works in both directions."""
        stops = self.stops
        ia, ib = stops.index(a), stops.index(b)
        if ia <= ib:
            return sum(seg.distance_km for seg in self.segments[ia:ib])
        else:
            return sum(seg.distance_km for seg in self.segments[ib:ia])

    def stops_between(self, origin: str, destination: str) -> list[str]:
        """All stops from origin to destination (inclusive), in travel order."""
        stops = self.stops
        ia, ib = stops.index(origin), stops.index(destination)
        if ia <= ib:
            return stops[ia: ib + 1]
        else:
            return stops[ib: ia + 1][::-1]


@dataclass
class Physics:
    battery_range_km: float
    charging_duration_min: float
    speed_kmh: float

    def travel_time_min(self, distance_km: float) -> float:
        return distance_km / self.speed_kmh * 60.0


@dataclass
class BusSpec:
    id: str
    operator: str
    direction: str       # "BK" or "KB"
    departure_hhmm: str  # "19:00"
    origin: str
    destination: str

    @property
    def departure_min(self) -> float:
        h, m = self.departure_hhmm.split(":")
        return int(h) * 60 + int(m)


@dataclass
class Weights:
    individual: float = 1.0
    operator: float = 1.0
    overall: float = 1.0

    def as_dict(self) -> dict:
        return {"individual": self.individual, "operator": self.operator, "overall": self.overall}


# ---------------------------------------------------------------------------
# Output types
# ---------------------------------------------------------------------------

@dataclass
class ChargingStop:
    station: str
    arrive_min: float    # when bus arrives at station (may wait)
    wait_min: float      # time waiting for charger
    charge_start_min: float
    charge_end_min: float


@dataclass
class BusSchedule:
    bus_id: str
    operator: str
    direction: str
    departure_min: float
    origin: str
    destination: str
    charging_stops: list[ChargingStop]
    arrival_min: float   # at final destination
    total_wait_min: float

    def timeline_rows(self) -> list[dict]:
        """Flat list of events for table display."""
        rows = []
        for cs in self.charging_stops:
            rows.append({
                "event": f"Arrive {cs.station}",
                "time": _fmt(cs.arrive_min),
                "wait_min": round(cs.wait_min, 1),
                "charge_start": _fmt(cs.charge_start_min),
                "charge_end": _fmt(cs.charge_end_min),
            })
        rows.append({"event": f"Arrive {self.destination}", "time": _fmt(self.arrival_min),
                     "wait_min": 0, "charge_start": "—", "charge_end": "—"})
        return rows


def _fmt(minutes: float) -> str:
    total_minutes = int(minutes)
    h = (total_minutes // 60) % 24   # wrap around midnight
    m = total_minutes % 60
    return f"{h:02d}:{m:02d}"


# ---------------------------------------------------------------------------
# Scenario loader
# ---------------------------------------------------------------------------

def load_scenario(path: str | Path) -> tuple[list[BusSpec], Route, Physics, Weights, dict]:
    with open(path) as f:
        raw = json.load(f)

    segments = [Segment(s["from"], s["to"], s["distance_km"]) for s in raw["route"]["segments"]]
    stops = [segments[0].from_stop] + [s.to_stop for s in segments]
    route = Route(
        stops=stops,
        segments=segments,
        scheduling_stations=raw["route"]["scheduling_stations"],
        chargers_per_station=raw["route"]["chargers_per_station"],
    )

    phys = Physics(**raw["physics"])
    weights = Weights(**raw["weights"])

    buses = []
    for b in raw["buses"]:
        direction = b["direction"]
        if direction == "BK":
            origin, destination = stops[0], stops[-1]
        else:
            origin, destination = stops[-1], stops[0]
        buses.append(BusSpec(
            id=b["id"],
            operator=b["operator"],
            direction=direction,
            departure_hhmm=b["departure"],
            origin=origin,
            destination=destination,
        ))

    meta = {"id": raw["id"], "name": raw["name"], "description": raw["description"]}
    return buses, route, phys, weights, meta


# ---------------------------------------------------------------------------
# Valid charging plan enumeration
# ---------------------------------------------------------------------------

def valid_charging_plans(bus: BusSpec, route: Route, phys: Physics) -> list[list[str]]:
    """
    Return all subsets of scheduling_stations (in route order) such that:
      - The bus visits those stations (they lie on its path).
      - No consecutive pair of stops (including origin/destination) is > battery_range_km apart.
    """
    all_stops = route.stops_between(bus.origin, bus.destination)
    candidate_stations = [s for s in all_stops if s in route.scheduling_stations]

    valid = []
    # Try every subset of candidate_stations
    for r in range(len(candidate_stations) + 1):
        for combo in itertools.combinations(candidate_stations, r):
            plan_stops = [bus.origin] + list(combo) + [bus.destination]
            ok = True
            for i in range(len(plan_stops) - 1):
                d = route.distance_between(plan_stops[i], plan_stops[i + 1])
                if d > phys.battery_range_km:
                    ok = False
                    break
            if ok:
                valid.append(list(combo))
    return valid


# ---------------------------------------------------------------------------
# Simulation state
# ---------------------------------------------------------------------------

class StationQueue:
    """Tracks when each charger slot at a station becomes free."""

    def __init__(self, route: Route):
        # charger_free[station] = sorted list of times when each charger is next free
        self.charger_free: dict[str, list[float]] = {}
        for station, count in route.chargers_per_station.items():
            self.charger_free[station] = [0.0] * count

    def earliest_slot(self, station: str, bus_arrives: float) -> tuple[float, float]:
        """Return (wait_min, charge_start_min) for the earliest available charger."""
        slots = self.charger_free[station]
        earliest = min(slots)
        charge_start = max(earliest, bus_arrives)
        wait = charge_start - bus_arrives
        return wait, charge_start

    def book(self, station: str, charge_start: float, duration: float):
        """Reserve the earliest slot."""
        slots = self.charger_free[station]
        idx = slots.index(min(slots))
        slots[idx] = charge_start + duration


# ---------------------------------------------------------------------------
# Cost functions (soft rules — add new ones here freely)
# ---------------------------------------------------------------------------

def individual_penalty(charging_stops: list[ChargingStop]) -> float:
    """Penalise total wait time for a single bus."""
    return sum(cs.wait_min for cs in charging_stops)


def operator_penalty(bus: BusSpec, all_schedules: list[BusSchedule]) -> float:
    """
    Penalise variance in total_wait_min across buses of the same operator.
    Lower variance = operator's fleet runs more evenly.
    """
    peer_waits = [s.total_wait_min for s in all_schedules if s.operator == bus.operator]
    if len(peer_waits) < 2:
        return 0.0
    mean = sum(peer_waits) / len(peer_waits)
    variance = sum((w - mean) ** 2 for w in peer_waits) / len(peer_waits)
    return variance ** 0.5   # stddev


def overall_penalty(arrival_min: float, departure_min: float) -> float:
    """Penalise total trip time (departure to arrival)."""
    return arrival_min - departure_min


def score_plan(
    bus: BusSpec,
    stops: list[str],
    route: Route,
    phys: Physics,
    weights: Weights,
    station_queue: StationQueue,
    all_schedules: list[BusSchedule],
) -> tuple[float, list[ChargingStop], float]:
    """
    Simulate this bus's journey given a charging plan, compute cost.
    Returns (cost, charging_stops, arrival_min).
    Does NOT modify station_queue.
    """
    # Simulate timeline
    t = bus.departure_min
    charging_stops = []
    plan_stops = [bus.origin] + stops + [bus.destination]

    # We clone the charger state for simulation (don't commit yet)
    sim_free: dict[str, list[float]] = {
        s: list(v) for s, v in station_queue.charger_free.items()
    }

    for i in range(len(plan_stops) - 1):
        current = plan_stops[i]
        nxt = plan_stops[i + 1]
        dist = route.distance_between(current, nxt)
        t += phys.travel_time_min(dist)

        if nxt in route.scheduling_stations and nxt != bus.destination:
            # Find earliest charger slot in sim
            slots = sim_free[nxt]
            earliest = min(slots)
            charge_start = max(earliest, t)
            wait = charge_start - t
            charge_end = charge_start + phys.charging_duration_min

            charging_stops.append(ChargingStop(
                station=nxt,
                arrive_min=t,
                wait_min=wait,
                charge_start_min=charge_start,
                charge_end_min=charge_end,
            ))

            # Update sim state
            idx = slots.index(min(slots))
            slots[idx] = charge_end
            t = charge_end

    arrival_min = t

    # Travel remaining if last stop isn't destination yet
    if plan_stops[-1] != bus.destination:
        dist = route.distance_between(plan_stops[-1], bus.destination)
        arrival_min += phys.travel_time_min(dist)

    total_wait = sum(cs.wait_min for cs in charging_stops)

    # Weighted cost
    ind = individual_penalty(charging_stops)

    # For operator penalty, simulate a provisional schedule
    provisional = BusSchedule(
        bus_id=bus.id, operator=bus.operator, direction=bus.direction,
        departure_min=bus.departure_min, origin=bus.origin, destination=bus.destination,
        charging_stops=charging_stops, arrival_min=arrival_min, total_wait_min=total_wait,
    )
    op = operator_penalty(bus, all_schedules + [provisional])
    ov = overall_penalty(arrival_min, bus.departure_min)

    cost = (weights.individual * ind
            + weights.operator * op
            + weights.overall * ov)

    return cost, charging_stops, arrival_min


# ---------------------------------------------------------------------------
# Main scheduler
# ---------------------------------------------------------------------------

def run_scheduler(buses: list[BusSpec], route: Route, phys: Physics, weights: Weights) -> list[BusSchedule]:
    """
    Run the greedy weighted scheduler.
    Processes buses in departure order. For each bus, picks the valid charging plan
    with the lowest weighted cost, books the charger slots, records the schedule.
    """
    station_queue = StationQueue(route)
    schedules: list[BusSchedule] = []

    # Sort by departure so earlier buses get first pick of chargers
    sorted_buses = sorted(buses, key=lambda b: b.departure_min)

    for bus in sorted_buses:
        plans = valid_charging_plans(bus, route, phys)
        if not plans:
            raise ValueError(f"No valid charging plan for {bus.id}. Check route and battery range.")

        best_cost = float("inf")
        best_stops: list[str] = []
        best_cs: list[ChargingStop] = []
        best_arrival = 0.0

        for stops in plans:
            cost, cs, arrival = score_plan(bus, stops, route, phys, weights, station_queue, schedules)
            if cost < best_cost:
                best_cost = cost
                best_stops = stops
                best_cs = cs
                best_arrival = arrival

        # Commit the best plan to the station queue
        for cs in best_cs:
            station_queue.book(cs.station, cs.charge_start_min, phys.charging_duration_min)

        total_wait = sum(cs.wait_min for cs in best_cs)
        schedules.append(BusSchedule(
            bus_id=bus.id,
            operator=bus.operator,
            direction=bus.direction,
            departure_min=bus.departure_min,
            origin=bus.origin,
            destination=bus.destination,
            charging_stops=best_cs,
            arrival_min=best_arrival,
            total_wait_min=total_wait,
        ))

    return schedules


# ---------------------------------------------------------------------------
# Per-station view helper
# ---------------------------------------------------------------------------

def station_order(schedules: list[BusSchedule], stations: list[str]) -> dict[str, list[dict]]:
    """For each station, return buses in the order they charged, with timing."""
    result: dict[str, list[dict]] = {s: [] for s in stations}
    for sched in schedules:
        for cs in sched.charging_stops:
            if cs.station in result:
                result[cs.station].append({
                    "bus_id": sched.bus_id,
                    "operator": sched.operator,
                    "direction": sched.direction,
                    "arrive": _fmt(cs.arrive_min),
                    "wait_min": round(cs.wait_min, 1),
                    "charge_start": _fmt(cs.charge_start_min),
                    "charge_end": _fmt(cs.charge_end_min),
                })
    for s in stations:
        result[s].sort(key=lambda x: x["charge_start"])
    return result
