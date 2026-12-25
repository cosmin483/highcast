# Data pipeline: architecture and design choices

## Goal

Collect everything needed to forecast a station's daily high and to score that forecast against a
market, automatically and reliably, from public APIs only.

## Sources

| Source | What | Why this one |
|---|---|---|
| Open-Meteo Previous Runs API | Hourly temperature forecasts as issued ~24 h earlier (`temperature_2m_previous_day1`) per weather model, archived since early 2024 | Training needs the forecasts *as they were known the day before*, not later corrections. This archive provides exactly that, keyless. |
| Open-Meteo Forecast API | The latest hourly forecasts per model | Live predictions |
| Iowa Environmental Mesonet ASOS archive | Raw routine METAR reports per airport | The markets resolve on these same reports, so they are the ground truth. IEM keeps years of them, for stations worldwide. |
| Polymarket Gamma API | Daily-temperature events, their temperature ranges, outcomes | Defines what to forecast and the correct answer |
| Polymarket CLOB API | Order books and hourly price history | The crowd's probability, live and historically |

Stations are not hard-coded: every station that appears in a market's description (e.g. "Dallas Love
Field (KDAL)") is added automatically, with its coordinates from IEM and its time zone from Open-Meteo.

## Flow

1. **Extract**: one module per source in `highcast/sources/`. A shared HTTP session (`highcast/http.py`)
   adds timeouts, retries with back-off on 429/5xx, and pacing per host (IEM asks for one request at a
   time).
2. **Validate**: `highcast/validate.py`. Each check returns the clean rows and a count of rejected rows
   *per reason*:
   - observations: missing temperature, outside −60…60 °C, timestamps in the future, duplicate
     timestamps (the precise reading wins), isolated spikes (>12 °C from both neighbours within 3 h)
   - forecasts: missing values, outside −60…60 °C
   - markets: titles that can't be parsed, missing station codes, unknown range labels, and range sets
     with gaps (a market must cover every possible temperature exactly once)
3. **Transform**:
   - METAR → temperature using the markets' own rules (`highcast/metar.py`): routine reports only,
     T-group tenths when present, else the whole-degree body value, °F = °C × 9/5 + 32 rounded half up.
   - observations → daily highs per *local* calendar day (time-zone and daylight-saving aware). A day
     counts as complete only with reports in at least 18 different hours, and never before it has ended.
   - hourly forecasts → daily maximum per model and local day (at least 20 hours required).
4. **Load**: idempotent upserts into PostgreSQL (`INSERT … ON CONFLICT`), so any job can be re-run or
   interrupted safely.
5. **Audit**: every job writes a row to `pipeline_runs` with start/end time, success, rows in, rows
   stored, rows rejected and the rejection reasons. The dashboard's *Data pipeline* page shows these.

## Storage

All temperatures are stored in °C; conversion to a market's unit happens only when comparing with that
market. Main tables: `stations`, `events`, `buckets`, `prices`, `observations`, `daily_highs`,
`forecasts`, `predictions`, `evaluations`, `model_runs`, `paper_bets`, `pipeline_runs`. The schema is in
`highcast/db.py` and is applied automatically on start.

## Schedule (worker)

| Every | Job |
|---|---|
| start-up | incremental backfill of all stations, first training if no model exists |
| 30 min | discover new and settled markets, settle paper bets |
| 10 min | order books, live predictions, paper bets |
| 60 min | new observations, rebuild daily highs, refresh archived and live forecasts |
| 6 h | price history for newly settled markets |
| weekly | retrain and choose a new champion |

## Decisions and trade-offs

- **PostgreSQL** over files: concurrent access from the worker and the dashboard, transactional upserts,
  and SQL for the dashboard's aggregations.
- **Self-discovering stations** instead of a fixed list: new cities on Polymarket are picked up with no
  code change. Two stations are seeded so training can start even if discovery fails.
- **Raw METAR, not a pre-computed daily maximum**: other daily summaries use different rounding or day
  boundaries; reproducing the market's exact rule avoids systematic one-degree errors.
- **Idempotent jobs over a job queue**: simpler, and a crash costs at most one interval.
