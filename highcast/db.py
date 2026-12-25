"""Database connection and schema. All temperatures are stored in °C."""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from typing import Any, Iterator

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
  icao        TEXT PRIMARY KEY,
  city        TEXT,
  lat         DOUBLE PRECISION,
  lon         DOUBLE PRECISION,
  timezone    TEXT,
  unit        TEXT NOT NULL DEFAULT 'F',      -- unit the markets for this station use: F or C
  added_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One Polymarket event = "Highest temperature in <city> on <date>?"
CREATE TABLE IF NOT EXISTS events (
  event_id      TEXT PRIMARY KEY,
  slug          TEXT,
  title         TEXT,
  city          TEXT,
  icao          TEXT REFERENCES stations(icao),
  target_date   DATE NOT NULL,
  unit          TEXT NOT NULL,
  closed        BOOLEAN NOT NULL DEFAULT FALSE,
  winning_label TEXT,
  fetched_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS events_date_idx ON events (target_date);

-- The temperature ranges ("48-49°F") an event is split into; one tradable token each.
CREATE TABLE IF NOT EXISTS buckets (
  token_id     TEXT PRIMARY KEY,
  event_id     TEXT NOT NULL REFERENCES events(event_id) ON DELETE CASCADE,
  label        TEXT NOT NULL,
  lo           INT,          -- inclusive, in market unit; NULL = open-ended below
  hi           INT,          -- inclusive, in market unit; NULL = open-ended above
  position     INT NOT NULL,
  won          BOOLEAN
);
CREATE INDEX IF NOT EXISTS buckets_event_idx ON buckets (event_id);

CREATE TABLE IF NOT EXISTS prices (
  token_id  TEXT NOT NULL,
  ts        TIMESTAMPTZ NOT NULL,
  price     DOUBLE PRECISION,   -- last/mid price as implied probability
  bid       DOUBLE PRECISION,
  ask       DOUBLE PRECISION,
  source    TEXT NOT NULL,      -- 'book' (live) or 'history' (backfill)
  PRIMARY KEY (token_id, ts)
);

-- Raw routine METAR observations from the airport station.
CREATE TABLE IF NOT EXISTS observations (
  icao      TEXT NOT NULL,
  obs_time  TIMESTAMPTZ NOT NULL,
  temp_c    DOUBLE PRECISION NOT NULL,
  precise   BOOLEAN NOT NULL,   -- true when taken from the T-group (tenths of a degree)
  raw       TEXT,
  PRIMARY KEY (icao, obs_time)
);

-- Highest temperature of each local calendar day, built from observations.
CREATE TABLE IF NOT EXISTS daily_highs (
  icao        TEXT NOT NULL,
  local_date  DATE NOT NULL,
  high_c      DOUBLE PRECISION NOT NULL,
  n_obs       INT NOT NULL,
  complete    BOOLEAN NOT NULL,  -- enough observations across the day to trust it
  PRIMARY KEY (icao, local_date)
);

-- Forecast daily maximum per weather model. lead = 'd1' (issued ~24h ahead, archived) or 'live'.
CREATE TABLE IF NOT EXISTS forecasts (
  icao        TEXT NOT NULL,
  local_date  DATE NOT NULL,
  model       TEXT NOT NULL,
  lead        TEXT NOT NULL,
  tmax_c      DOUBLE PRECISION,
  fetched_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (icao, local_date, model, lead)
);

CREATE TABLE IF NOT EXISTS model_runs (
  version     TEXT PRIMARY KEY,
  trained_at  TIMESTAMPTZ NOT NULL,
  algorithm   TEXT NOT NULL,
  champion    BOOLEAN NOT NULL DEFAULT FALSE,
  n_train     INT,
  n_test      INT,
  metrics     JSONB,          -- this model's holdout metrics
  comparison  JSONB,          -- every candidate's holdout metrics from the same run
  notes       TEXT
);

CREATE TABLE IF NOT EXISTS predictions (
  event_id       TEXT NOT NULL REFERENCES events(event_id) ON DELETE CASCADE,
  model_version  TEXT NOT NULL,
  made_at        TIMESTAMPTZ NOT NULL,
  mu_c           DOUBLE PRECISION NOT NULL,
  sigma_c        DOUBLE PRECISION NOT NULL,
  probs          JSONB NOT NULL,        -- token_id -> model probability
  market_probs   JSONB,                 -- token_id -> market probability at the time
  PRIMARY KEY (event_id, model_version)
);

CREATE TABLE IF NOT EXISTS paper_bets (
  id             BIGSERIAL PRIMARY KEY,
  event_id       TEXT NOT NULL REFERENCES events(event_id) ON DELETE CASCADE,
  token_id       TEXT NOT NULL,
  label          TEXT NOT NULL,
  model_version  TEXT NOT NULL,
  p_model        DOUBLE PRECISION NOT NULL,
  price          DOUBLE PRECISION NOT NULL,
  stake          DOUBLE PRECISION NOT NULL,
  placed_at      TIMESTAMPTZ NOT NULL,
  status         TEXT NOT NULL DEFAULT 'open',   -- open / won / lost / void
  pnl            DOUBLE PRECISION,
  settled_at     TIMESTAMPTZ,
  UNIQUE (event_id)
);

-- Out-of-sample predictions from each training run's holdout period (never seen in training).
CREATE TABLE IF NOT EXISTS evaluations (
  model_version  TEXT NOT NULL,
  icao           TEXT NOT NULL,
  local_date     DATE NOT NULL,
  mu_c           DOUBLE PRECISION NOT NULL,
  sigma_c        DOUBLE PRECISION NOT NULL,
  high_c         DOUBLE PRECISION NOT NULL,
  PRIMARY KEY (model_version, icao, local_date)
);

-- Every pipeline job writes one row here: the audit trail of the data pipeline.
CREATE TABLE IF NOT EXISTS pipeline_runs (
  id           BIGSERIAL PRIMARY KEY,
  job          TEXT NOT NULL,
  started_at   TIMESTAMPTZ NOT NULL,
  finished_at  TIMESTAMPTZ,
  ok           BOOLEAN,
  rows_in      INT DEFAULT 0,
  rows_out     INT DEFAULT 0,
  rejected     INT DEFAULT 0,
  details      JSONB
);
CREATE INDEX IF NOT EXISTS pipeline_runs_job_idx ON pipeline_runs (job, started_at DESC);
"""

_engine: Engine | None = None


def engine() -> Engine:
    global _engine
    if _engine is None:
        if not settings.database_url:
            raise RuntimeError("DATABASE_URL is not set (put it in the .env file)")
        url = settings.database_url
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        if url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url[len("postgresql://"):]
        _engine = create_engine(url, pool_pre_ping=True, pool_size=3, max_overflow=2)
    return _engine


def migrate() -> None:
    with engine().begin() as conn:
        conn.exec_driver_sql(SCHEMA)


def execute(sql: str, params: dict[str, Any] | list[dict[str, Any]] | None = None) -> None:
    with engine().begin() as conn:
        conn.execute(text(sql), params or {})


def read(sql: str, params: dict[str, Any] | None = None) -> pd.DataFrame:
    with engine().connect() as conn:
        return pd.read_sql(text(sql), conn, params=params or {})


def scalar(sql: str, params: dict[str, Any] | None = None) -> Any:
    with engine().connect() as conn:
        return conn.execute(text(sql), params or {}).scalar()


def insert_returning(sql: str, params: dict[str, Any] | None = None) -> Any:
    with engine().begin() as conn:
        return conn.execute(text(sql), params or {}).scalar()


def upsert(table: str, rows: list[dict[str, Any]], keys: list[str], update: list[str] | None = None) -> int:
    """Insert rows, updating `update` columns (or doing nothing) when the key already exists."""
    if not rows:
        return 0
    cols = list(rows[0].keys())
    conflict = (
        "DO UPDATE SET " + ", ".join(f"{c} = EXCLUDED.{c}" for c in update) if update else "DO NOTHING"
    )
    sql = (
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)}) "
        f"ON CONFLICT ({', '.join(keys)}) {conflict}"
    )
    with engine().begin() as conn:
        conn.execute(text(sql), rows)
    return len(rows)


@contextmanager
def pipeline_run(job: str) -> Iterator[dict[str, Any]]:
    """Record a pipeline job's outcome. The body fills in rows_in / rows_out / rejected / details."""
    stats: dict[str, Any] = {"rows_in": 0, "rows_out": 0, "rejected": 0, "details": {}}
    started = pd.Timestamp.now(tz="UTC")
    t0 = time.monotonic()
    run_id = insert_returning(
        "INSERT INTO pipeline_runs (job, started_at) VALUES (:job, :s) RETURNING id", {"job": job, "s": started}
    )
    ok = False
    try:
        yield stats
        ok = True
    except Exception as e:  # recorded, then re-raised for the caller to log
        stats["details"]["error"] = f"{type(e).__name__}: {e}"
        raise
    finally:
        stats["details"]["seconds"] = round(time.monotonic() - t0, 2)
        execute(
            """UPDATE pipeline_runs SET finished_at = now(), ok = :ok, rows_in = :i, rows_out = :o,
               rejected = :r, details = CAST(:d AS JSONB) WHERE id = :id""",
            {
                "ok": ok, "i": int(stats["rows_in"]), "o": int(stats["rows_out"]), "r": int(stats["rejected"]),
                "d": json.dumps(stats["details"], default=str), "id": run_id,
            },
        )
