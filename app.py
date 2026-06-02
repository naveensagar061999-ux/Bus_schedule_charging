"""
app.py — Streamlit UI for the Bus Charging Scheduler.

Layout:
  1. Scenario picker (dropdown)
  2. Scenario data view (raw input as a readable table)
  3. Per-bus timetable
  4. Per-station view
"""

import streamlit as st
import json
import pandas as pd
from pathlib import Path

from scheduler import load_scenario, run_scheduler, station_order, _fmt

# ---------------------------------------------------------------------------
# Page config
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="Bus Charging Scheduler",
    page_icon="🚌",
    layout="wide",
)

# ---------------------------------------------------------------------------
# Scenario discovery
# ---------------------------------------------------------------------------
SCENARIOS_DIR = Path(__file__).parent
scenario_files = sorted(SCENARIOS_DIR.glob("scenario_*.json"))

scenario_map: dict[str, Path] = {}
for f in scenario_files:
    with open(f) as fp:
        meta = json.load(fp)
    scenario_map[meta["name"]] = f

# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------
st.title("🚌 Bus Charging Scheduler")
st.markdown(
    "Schedules charging stops for electric buses on the **Bengaluru → A → B → C → D → Kochi** route."
)

if not scenario_map:
    st.error("No scenario files found in `scenarios/` directory.")
    st.stop()

# ---------------------------------------------------------------------------
# Scenario selector
# ---------------------------------------------------------------------------
selected_name = st.selectbox("Select a scenario", list(scenario_map.keys()))
scenario_path = scenario_map[selected_name]

buses, route, phys, weights, meta = load_scenario(scenario_path)

# ---------------------------------------------------------------------------
# Section 1: Scenario input
# ---------------------------------------------------------------------------
st.header("📋 Scenario Input")
col1, col2 = st.columns([2, 1])

with col1:
    st.subheader("Bus Departures")
    bus_rows = []
    for b in buses:
        bus_rows.append({
            "Bus ID": b.id,
            "Operator": b.operator.upper(),
            "Direction": "Bengaluru → Kochi" if b.direction == "BK" else "Kochi → Bengaluru",
            "Departure": b.departure_hhmm,
        })
    st.dataframe(pd.DataFrame(bus_rows), use_container_width=True, hide_index=True)

with col2:
    st.subheader("World Parameters")
    st.markdown(f"""
| Parameter | Value |
|-----------|-------|
| Battery range | {phys.battery_range_km} km |
| Charging time | {phys.charging_duration_min} min |
| Speed | {phys.speed_kmh} km/h |
| Chargers per station | {list(route.chargers_per_station.values())[0]} |
""")
    st.subheader("Weights")
    st.markdown(f"""
| Weight | Value |
|--------|-------|
| Individual | {weights.individual} |
| Operator | {weights.operator} |
| Overall | {weights.overall} |
""")

with st.expander("Route segments"):
    seg_rows = []
    for seg in route.segments:
        dist = seg.distance_km
        time_min = phys.travel_time_min(dist)
        seg_rows.append({
            "From": seg.from_stop,
            "To": seg.to_stop,
            "Distance (km)": dist,
            "Travel time (min)": round(time_min, 1),
        })
    st.dataframe(pd.DataFrame(seg_rows), use_container_width=True, hide_index=True)

# ---------------------------------------------------------------------------
# Run scheduler
# ---------------------------------------------------------------------------
with st.spinner("Running scheduler…"):
    schedules = run_scheduler(buses, route, phys, weights)

# ---------------------------------------------------------------------------
# Section 2: Per-bus timetable
# ---------------------------------------------------------------------------
st.header("🕐 Per-Bus Timetable")
st.caption("For each bus: charging stops with arrival, wait, charge window, and final arrival.")

# Operator colour map
OP_COLOURS = {"kpn": "🟦", "freshbus": "🟩", "flixbus": "🟧"}

# Two tabs: BK and KB directions
tab_bk, tab_kb = st.tabs(["Bengaluru → Kochi", "Kochi → Bengaluru"])

def render_bus_table(direction: str):
    dir_schedules = [s for s in schedules if s.direction == direction]
    dir_schedules.sort(key=lambda s: s.departure_min)

    for sched in dir_schedules:
        icon = OP_COLOURS.get(sched.operator, "⬜")
        label = (f"{icon} **{sched.bus_id}** "
                 f"({sched.operator.upper()})  "
                 f"dep {_fmt(sched.departure_min)} → "
                 f"arr {_fmt(sched.arrival_min)}  "
                 f"| total wait: **{round(sched.total_wait_min, 1)} min**")
        with st.expander(label, expanded=False):
            rows = []
            rows.append({
                "Event": f"Depart {sched.origin}",
                "Time": _fmt(sched.departure_min),
                "Wait (min)": "—",
                "Charge Start": "—",
                "Charge End": "—",
            })
            for cs in sched.charging_stops:
                rows.append({
                    "Event": f"⚡ Charge at {cs.station}",
                    "Time": _fmt(cs.arrive_min),
                    "Wait (min)": round(cs.wait_min, 1),
                    "Charge Start": _fmt(cs.charge_start_min),
                    "Charge End": _fmt(cs.charge_end_min),
                })
            rows.append({
                "Event": f"Arrive {sched.destination}",
                "Time": _fmt(sched.arrival_min),
                "Wait (min)": "—",
                "Charge Start": "—",
                "Charge End": "—",
            })
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

with tab_bk:
    render_bus_table("BK")

with tab_kb:
    render_bus_table("KB")

# ---------------------------------------------------------------------------
# Section 3: Per-station view
# ---------------------------------------------------------------------------
st.header("🏭 Per-Station Charging Order")
st.caption("Buses at each station in the order they charged (sorted by charge_start).")

station_data = station_order(schedules, route.scheduling_stations)

cols = st.columns(len(route.scheduling_stations))
for col, station in zip(cols, route.scheduling_stations):
    with col:
        st.subheader(f"Station {station}")
        rows = station_data[station]
        if rows:
            df = pd.DataFrame(rows).rename(columns={
                "bus_id": "Bus",
                "operator": "Operator",
                "direction": "Dir",
                "arrive": "Arrive",
                "wait_min": "Wait (min)",
                "charge_start": "Start",
                "charge_end": "End",
            })
            df["Operator"] = df["Operator"].str.upper()
            st.dataframe(df, use_container_width=True, hide_index=True)
        else:
            st.info("No buses charged here.")

# ---------------------------------------------------------------------------
# Footer
# ---------------------------------------------------------------------------
st.markdown("---")
st.caption(
    "Scheduler: greedy weighted-cost simulation | "
    "Weights are soft rules | Hard rules (range, 1 charger/station) always enforced."
)
