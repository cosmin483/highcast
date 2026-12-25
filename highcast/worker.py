"""Always-on worker: keeps the data fresh, predicts upcoming markets and retrains every week."""
from __future__ import annotations

import datetime as dt
import logging
import signal
import time
from typing import Callable

import pandas as pd

from . import db, models, paper, pipeline
from .config import settings

log = logging.getLogger(__name__)


def _graceful(*_):
    # Every write is its own transaction, so stopping mid-job leaves nothing half-written.
    log.info("stopping")
    raise SystemExit(0)


def _safe(name: str, fn: Callable[[], None]) -> None:
    try:
        fn()
    except Exception:
        log.exception("%s failed", name)


def refresh_weather() -> None:
    today = dt.date.today()
    for s in pipeline.stations().itertuples():
        _safe(f"observations {s.icao}",
              lambda s=s: pipeline.update_observations(s.icao, s.timezone, today - dt.timedelta(days=3), today))
        _safe(f"archived forecasts {s.icao}",
              lambda s=s: pipeline.update_archived_forecasts(s.icao, s.lat, s.lon, s.timezone,
                                                             today - dt.timedelta(days=10), today))
    pipeline.update_live_forecasts()


def markets_and_settle() -> None:
    pipeline.discover_events(closed=False)
    pipeline.discover_events(closed=True, max_events=400)
    paper.settle()


def prices_and_predict() -> None:
    pipeline.refresh_prices()
    paper.predict_and_bet()


def due_for_retrain() -> bool:
    last = db.scalar("SELECT max(trained_at) FROM model_runs")
    now = pd.Timestamp.now(tz="UTC")
    if last is None:
        return True
    last = pd.Timestamp(last)
    return (now.weekday() == settings.retrain_weekday and now.hour >= settings.retrain_hour_utc
            and now - last > pd.Timedelta(days=5)) or now - last > pd.Timedelta(days=8)


def retrain() -> None:
    pipeline.backfill_price_history()
    models.train_and_select()


def run() -> None:
    signal.signal(signal.SIGTERM, _graceful)
    signal.signal(signal.SIGINT, _graceful)
    db.migrate()
    log.info("database ready")

    first_run = db.scalar("SELECT count(*) FROM stations") == 0
    if first_run:
        log.info("first start: downloading history (this can take 10-30 minutes)")
    _safe("backfill", pipeline.backfill)
    if models.champion() is None:
        _safe("initial training", models.train_and_select)

    jobs: list[tuple[str, Callable[[], None], int]] = [
        ("markets", markets_and_settle, settings.markets_every),
        ("prices", prices_and_predict, settings.prices_every),
        ("weather", refresh_weather, settings.observations_every),
        ("price history", lambda: pipeline.backfill_price_history(limit=200), 6 * 3600),
    ]
    next_run = {name: 0.0 for name, _, _ in jobs}
    next_retrain_check = 0.0
    while True:
        now = time.monotonic()
        for name, fn, every in jobs:
            if now >= next_run[name]:
                _safe(name, fn)
                next_run[name] = time.monotonic() + every
        if now >= next_retrain_check:
            if due_for_retrain():
                log.info("weekly retraining")
                _safe("retrain", retrain)
            next_retrain_check = time.monotonic() + 1800
        time.sleep(5)
