# Bus Charging Scheduler

A Python + Streamlit app that schedules charging stops for electric buses on a fixed route (Bengaluru → A → B → C → D → Kochi), enforcing hard constraints and optimising soft objectives via tunable weights.

---

## How to run locally

### 1. Clone the repo
```bash
https://github.com/naveensagar061999-ux/Bus_schedule_charging

```

### 2. Create a virtual environment (optional but recommended)
```bash
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
```

### 3. Install dependencies
```bash
pip install -r requirements.txt
```

### 4. Launch the app
```bash
streamlit run app.py
```

The app opens at `http://localhost:8501`.

---

## How to change a weight

Open `scenarios/scenario_X.json` and edit the `weights` block:

```json
"weights": {
  "individual": 1.0,
  "operator": 2.0,
  "overall": 1.0
}
```

That's it. Reload the app. No code changes needed.

| Weight key | What it controls |
|------------ |----------------|
| `individual` | Penalty for total wait time per bus |
| `operator` | Penalty for uneven wait-time spread within one operator's fleet |
| `overall` | Penalty for total trip duration (departure → arrival) |

---

## How to add a new rule

### Adding a new soft rule (cost function)

1. Write a function in `scheduler.py` that takes whatever inputs it needs and returns a float cost:

```python
def electricity_cost_penalty(charging_stops: list[ChargingStop], tariff: dict) -> float:
    """Penalise charging during peak-tariff hours."""
    cost = 0.0
    for cs in charging_stops:
        hour = int(cs.charge_start_min // 60) % 24
        cost += tariff.get(hour, 1.0)
    return cost
```

2. Add a weight key to the `Weights` dataclass:

```python
@dataclass
class Weights:
    individual: float = 1.0
    operator:   float = 1.0
    overall:    float = 1.0
    electricity: float = 0.5   # ← add this
```

3. Add the penalty to the cost line in `score_plan()`:

```python
cost = (weights.individual * ind
      + weights.operator   * op
      + weights.overall    * ov
      + weights.electricity * electricity_cost_penalty(charging_stops, TARIFF))
```

4. Add `"electricity": 0.5` to the `weights` block in any scenario JSON.

### Adding a new hard rule

Add a guard inside `valid_charging_plans()` (for plan-level constraints) or inside the simulation loop in `score_plan()` (for per-stop constraints). Hard rules return an invalid plan, so they're automatically excluded before scoring.

---

## How to add a new scenario

Create `scenario_6.json` in the same folder following the same schema. The app discovers all `scenario_*.json` files automatically — no code change required.

---

## Project structure

```
bus-charging-scheduler/
├── app.py              ← Streamlit UI (display only, no logic)
├── scheduler.py        ← All scheduling logic
├── requirements.txt
├── README.md
├── ARCHITECTURE.md
├── scenario_1.json
├── scenario_2.json
├── scenario_3.json
├── scenario_4.json
└── scenario_5.json
```

---

## Hosting on Streamlit Community Cloud

1. Push the repo to GitHub (must be public).
2. Go to [share.streamlit.io](https://share.streamlit.io).
3. Click **New app**, point it at your repo, set the main file to `app.py`.
4. Deploy. Done.
