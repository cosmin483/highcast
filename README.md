# Highcast

Forecasts tomorrow's highest temperature at airport weather stations, turns each forecast into a
probability for every temperature range, and compares those probabilities with the crowd forecast on
Polymarket's daily-temperature markets. Paper bets (no real money) test whether the forecast beats the
crowd.

It has three parts:

- **Data pipeline**: collects, validates and stores data from four public APIs, every few minutes.
- **Machine-learning lifecycle**: trains several candidate models every week, tests them on recent days
  they never saw, deploys the best one and writes a report on it.
- **Dashboard**: shows the forecasts, the track record and the pipeline's health in plain language.

```
 Open-Meteo ──────────┐  archived day-ahead forecasts (training) + latest forecasts (live)
 Iowa Env. Mesonet ───┤  routine METAR reports from the airport stations (ground truth)
 Polymarket Gamma ────┤  daily-temperature events, their temperature ranges and outcomes
 Polymarket CLOB ─────┘  order books (live) and hourly price history (backtests)
          │
          ▼
   extract → validate → transform → load (PostgreSQL)       highcast/pipeline.py, validate.py
          │
          ▼
   features → candidates → holdout evaluation → champion    highcast/features.py, models.py
          │
          ▼
   live predictions → paper bets → settlement               highcast/paper.py
          │
          ▼
   dashboard (FastAPI + server-rendered pages + SVG charts) highcast/web/
```

More detail: [docs/architecture.md](docs/architecture.md) (pipeline), [docs/model.md](docs/model.md)
(machine learning), [docs/dashboard.md](docs/dashboard.md) (dashboard design).

## Running it on a home PC

**Windows**: open PowerShell as Administrator and run

```
irm https://raw.githubusercontent.com/cosmin483/highcast/main/scripts/install-windows.ps1 | iex
```

It installs Python, Git and PostgreSQL if they are missing (an existing PostgreSQL 17, for example
LopyMarket's, is reused), puts the app in `C:\Highcast`, asks for a dashboard password, and registers two
tasks that start when Windows boots. The dashboard is then on http://localhost:3001, and on other
devices at the address the installer prints. Logs are in `C:\Highcast\logs`. Run the same command again
to update.

**Raspberry Pi / Linux**:

```
curl -fsSL https://raw.githubusercontent.com/cosmin483/highcast/main/scripts/install-linux.sh | sudo bash
```

The first start downloads about two years of history and trains the first model: allow 20–40 minutes
before the forecasts appear.

## Running it by hand

```
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
echo "DATABASE_URL=postgresql://user:pass@localhost:5432/highcast" > .env
.venv/bin/python -m highcast worker     # pipeline, predictions, weekly retraining
.venv/bin/python -m highcast serve      # dashboard on :3001
.venv/bin/python -m highcast backfill   # one-off history download
.venv/bin/python -m highcast train      # train and choose a model now
.venv/bin/python -m highcast status     # row counts
```

## Tests

```
.venv/bin/python -m pytest
```

Unit tests cover METAR parsing and the markets' rounding rules, bucket parsing, probabilities, validation
and leakage-free features. `tests/mock_apis.py` simulates all four APIs from one synthetic weather
history, so the whole system can run offline:

```
.venv/bin/python tests/mock_apis.py 4020 &
export OPEN_METEO_FORECAST_URL=http://localhost:4020/openmeteo/v1/forecast \
       OPEN_METEO_PREVIOUS_URL=http://localhost:4020/previous/v1/forecast \
       IEM_ASOS_URL=http://localhost:4020/iem/asos.py \
       GAMMA_API_URL=http://localhost:4020/gamma CLOB_API_URL=http://localhost:4020/clob \
       HISTORY_START=$(date -d '-380 days' +%F)
.venv/bin/python -m highcast worker
```

## Settings

Set in `.env` or as environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | (required) | PostgreSQL connection string |
| `DASHBOARD_PASSWORD` | empty | Turns on the sign-in page |
| `PORT` | 3001 | Dashboard port |
| `WEATHER_MODELS` | `ecmwf_ifs025,gfs_seamless,icon_seamless,gem_seamless` | Open-Meteo models used as features |
| `HISTORY_START` | 2024-01-01 | Earliest day to download (archived forecasts start around here) |
| `HOLDOUT_DAYS` | 60 | Most recent days kept out of training for evaluation |
| `RETRAIN_WEEKDAY` / `RETRAIN_HOUR_UTC` | 6 / 3 | Weekly retraining time (Sunday 03:00 UTC) |
| `MIN_EDGE` | 0.08 | Model probability minus price needed for a paper bet |
| `MIN_MODEL_PROB` | 0.15 | Minimum model probability for a paper bet |
| `PAPER_STAKE_USD` | 10 | Size of each paper bet |

## Data sources and licences

- Weather forecasts: [Open-Meteo.com](https://open-meteo.com/), CC BY 4.0, free for non-commercial use.
- Observations: [Iowa Environmental Mesonet](https://mesonet.agron.iastate.edu/) ASOS/METAR archive.
- Markets and prices: Polymarket's public Gamma and CLOB APIs (read-only, no account).
- Font: Figtree, SIL Open Font License.
