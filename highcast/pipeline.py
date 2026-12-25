"""ETL jobs: extract from the public APIs, validate and transform, load into Postgres.

Every job is idempotent (safe to re-run) and logs a row in `pipeline_runs`.
"""
from __future__ import annotations

import datetime as dt
import logging
from collections import Counter

import pandas as pd

from . import db, validate
from .config import settings
from .markets import detect_unit, parse_bucket, parse_station, parse_title
from .metar import parse_temperature
from .sources import iem, openmeteo, polymarket

log = logging.getLogger(__name__)

# Stations known to have daily-temperature markets, so training can start even before discovery runs.
SEED_STATIONS = {"KDAL": ("Dallas", "F"), "KORD": ("Chicago", "F")}


# ---- stations -------------------------------------------------------------------

def ensure_station(icao: str, city: str, unit: str) -> bool:
    if db.scalar("SELECT 1 FROM stations WHERE icao = :i", {"i": icao}):
        return True
    loc = iem.station_location(icao)
    if not loc:
        log.warning("no location found for station %s; skipping it", icao)
        return False
    tz = openmeteo.station_timezone(*loc)
    db.upsert("stations", [{"icao": icao, "city": city, "lat": loc[0], "lon": loc[1], "timezone": tz, "unit": unit}],
              ["icao"])
    log.info("added station %s (%s) at %.3f, %.3f, %s", icao, city, loc[0], loc[1], tz)
    return True


def stations() -> pd.DataFrame:
    return db.read("SELECT * FROM stations ORDER BY icao")


# ---- markets --------------------------------------------------------------------

def discover_events(closed: bool, max_events: int = 500) -> None:
    job = "discover_closed_events" if closed else "discover_open_events"
    with db.pipeline_run(job) as run:
        events = polymarket.temperature_events(closed=closed, max_events=max_events)
        run["rows_in"] = len(events)
        reasons: Counter = Counter()
        cutoff = dt.date.today() - dt.timedelta(days=settings.market_backfill_days)
        for e in events:
            fallback_year = int(str(e.get("endDate") or e.get("startDate") or dt.date.today())[:4])
            parsed = parse_title(e.get("title", ""), fallback_year)
            if not parsed:
                reasons["title not understood"] += 1
                continue
            city, target = parsed
            if closed and target < cutoff:
                continue
            markets = e.get("markets") or []
            desc = " ".join([e.get("description") or ""] + [m.get("description") or "" for m in markets[:1]])
            icao = parse_station(desc)
            if not icao:
                reasons["no station in description"] += 1
                continue
            buckets = polymarket.event_buckets(e)
            parsed_buckets = [(b, parse_bucket(b["label"])) for b in buckets]
            if not buckets or any(pb is None for _, pb in parsed_buckets):
                reasons["bucket label not understood"] += 1
                continue
            if not validate.buckets_cover_everything([pb for _, pb in parsed_buckets]):
                reasons["buckets leave gaps"] += 1
                continue
            unit = detect_unit([b["label"] for b in buckets], desc)
            if not ensure_station(icao, city, unit):
                reasons["station location unknown"] += 1
                continue
            winner = next((b["label"] for b in buckets if b["won"]), None)
            is_closed = bool(e.get("closed")) or winner is not None
            db.upsert("events", [{
                "event_id": str(e["id"]), "slug": e.get("slug"), "title": e.get("title"), "city": city,
                "icao": icao, "target_date": target, "unit": unit, "closed": is_closed, "winning_label": winner,
                "fetched_at": pd.Timestamp.now(tz="UTC"),
            }], ["event_id"], update=["closed", "winning_label", "fetched_at", "title"])
            ordered = sorted(parsed_buckets, key=lambda x: (-1e9 if x[1].lo is None else x[1].lo))
            db.upsert("buckets", [{
                "token_id": b["token_id"], "event_id": str(e["id"]), "label": b["label"],
                "lo": pb.lo, "hi": pb.hi, "position": i, "won": b["won"],
            } for i, (b, pb) in enumerate(ordered)], ["token_id"], update=["won", "label", "lo", "hi", "position"])
            # Gamma's current prices are a free first price point for every bucket.
            now = pd.Timestamp.now(tz="UTC").floor("min")
            db.upsert("prices", [{
                "token_id": b["token_id"], "ts": now, "price": b["price"], "bid": None, "ask": None, "source": "gamma",
            } for b in buckets if b["price"] is not None and not is_closed], ["token_id", "ts"])
            run["rows_out"] += 1
        run["rejected"] = sum(reasons.values())
        run["details"]["rejected_by_reason"] = dict(reasons)


def refresh_prices() -> None:
    """Best bid/ask for every bucket of events that haven't happened yet."""
    with db.pipeline_run("refresh_prices") as run:
        tokens = db.read("""
            SELECT b.token_id FROM buckets b JOIN events e USING (event_id)
            WHERE NOT e.closed AND e.target_date >= CURRENT_DATE - 1""")["token_id"].tolist()
        run["rows_in"] = len(tokens)
        if not tokens:
            return
        quotes = polymarket.books(tokens)
        now = pd.Timestamp.now(tz="UTC").floor("min")
        rows = []
        for t, q in quotes.items():
            bid, ask = q["bid"], q["ask"]
            mid = (bid + ask) / 2 if bid is not None and ask is not None else (ask if bid is None else bid)
            if mid is None:
                continue
            rows.append({"token_id": t, "ts": now, "price": mid, "bid": bid, "ask": ask, "source": "book"})
        run["rows_out"] = db.upsert("prices", rows, ["token_id", "ts"], update=["price", "bid", "ask", "source"])


def backfill_price_history(limit: int = 300) -> None:
    """Hourly price history for settled events, used to compare the model with the market."""
    with db.pipeline_run("backfill_price_history") as run:
        todo = db.read("""
            SELECT b.token_id, e.target_date FROM buckets b JOIN events e USING (event_id)
            WHERE e.closed AND NOT EXISTS (SELECT 1 FROM prices p WHERE p.token_id = b.token_id AND p.source = 'history')
            ORDER BY e.target_date DESC LIMIT :n""", {"n": limit})
        run["rows_in"] = len(todo)
        rows = []
        for r in todo.itertuples():
            start = int(pd.Timestamp(r.target_date - dt.timedelta(days=3), tz="UTC").timestamp())
            end = int(pd.Timestamp(r.target_date + dt.timedelta(days=1), tz="UTC").timestamp())
            try:
                hist = polymarket.price_history(r.token_id, start, end)
            except Exception as e:  # one bad token shouldn't stop the batch
                log.warning("price history failed for %s: %s", r.token_id, e)
                continue
            if not hist:  # remember that we tried, so it isn't requested forever
                hist = [(end, float("nan"))]
            rows += [{"token_id": r.token_id, "ts": pd.Timestamp(t, unit="s", tz="UTC"),
                      "price": None if p != p else p, "bid": None, "ask": None, "source": "history"} for t, p in hist]
        run["rows_out"] = db.upsert("prices", rows, ["token_id", "ts"])


# ---- observations ---------------------------------------------------------------

def update_observations(icao: str, tz: str, start: dt.date, end: dt.date) -> None:
    with db.pipeline_run("observations") as run:
        run["details"]["station"] = icao
        frames = []
        chunk = start
        while chunk <= end:  # IEM prefers modest requests
            chunk_end = min(end, chunk + dt.timedelta(days=180))
            frames.append(iem.fetch_metars(icao, chunk, chunk_end))
            chunk = chunk_end + dt.timedelta(days=1)
        raw = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        run["rows_in"] = len(raw)
        if raw.empty:
            return
        readings = raw["metar"].fillna("").map(parse_temperature)
        df = pd.DataFrame({
            "icao": icao, "obs_time": raw["obs_time"],
            "temp_c": [r.temp_c if r else None for r in readings],
            "precise": [bool(r and r.precise) for r in readings],
            "raw": raw["metar"],
        })
        df["temp_c"] = pd.to_numeric(df["temp_c"])
        clean, rejected = validate.observations(df)
        run["rejected"] = sum(rejected.values())
        run["details"]["rejected_by_reason"] = dict(rejected)
        run["rows_out"] = db.upsert("observations", clean.to_dict("records"), ["icao", "obs_time"],
                                    update=["temp_c", "precise", "raw"])
    rebuild_daily_highs(icao, tz, start - dt.timedelta(days=1), end + dt.timedelta(days=1))


def rebuild_daily_highs(icao: str, tz: str, start: dt.date, end: dt.date) -> None:
    obs = db.read("""SELECT obs_time, temp_c FROM observations
                     WHERE icao = :i AND obs_time BETWEEN :s AND :e""",
                  {"i": icao, "s": pd.Timestamp(start, tz="UTC") - pd.Timedelta(days=1),
                   "e": pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=2)})
    if obs.empty:
        return
    obs["obs_time"] = pd.to_datetime(obs["obs_time"], utc=True)
    highs = validate.daily_highs(obs, tz)
    highs = highs[(highs["local_date"] >= start) & (highs["local_date"] <= end)]
    today_local = pd.Timestamp.now(tz=tz).date()
    highs.loc[highs["local_date"] >= today_local, "complete"] = False  # the day isn't over yet
    highs["icao"] = icao
    db.upsert("daily_highs", highs[["icao", "local_date", "high_c", "n_obs", "complete"]].to_dict("records"),
              ["icao", "local_date"], update=["high_c", "n_obs", "complete"])


# ---- forecasts --------------------------------------------------------------------

def update_archived_forecasts(icao: str, lat: float, lon: float, tz: str, start: dt.date, end: dt.date) -> None:
    with db.pipeline_run("archived_forecasts") as run:
        run["details"]["station"] = icao
        frames = []
        chunk = start
        while chunk <= end:
            chunk_end = min(end, chunk + dt.timedelta(days=90))
            frames.append(openmeteo.archived_day_ahead(lat, lon, tz, chunk, chunk_end))
            chunk = chunk_end + dt.timedelta(days=1)
        df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=["local_date", "model", "tmax_c"])
        run["rows_in"] = len(df)
        clean, rejected = validate.forecasts(df)
        run["rejected"] = sum(rejected.values())
        run["details"]["rejected_by_reason"] = dict(rejected)
        clean = clean.assign(icao=icao, lead="d1", fetched_at=pd.Timestamp.now(tz="UTC"))
        run["rows_out"] = db.upsert("forecasts", clean.to_dict("records"), ["icao", "local_date", "model", "lead"],
                                    update=["tmax_c", "fetched_at"])


def update_live_forecasts() -> None:
    with db.pipeline_run("live_forecasts") as run:
        rows = []
        for s in stations().itertuples():
            try:
                df = openmeteo.live_forecast(s.lat, s.lon, s.timezone)
            except Exception as e:
                log.warning("live forecast failed for %s: %s", s.icao, e)
                run["details"].setdefault("failed", []).append(s.icao)
                continue
            clean, rejected = validate.forecasts(df)
            run["rows_in"] += len(df)
            run["rejected"] += sum(rejected.values())
            rows += clean.assign(icao=s.icao, lead="live", fetched_at=pd.Timestamp.now(tz="UTC")).to_dict("records")
        run["rows_out"] = db.upsert("forecasts", rows, ["icao", "local_date", "model", "lead"],
                                    update=["tmax_c", "fetched_at"])


# ---- orchestration ------------------------------------------------------------------

def _last(table: str, col: str, icao: str, extra: str = "") -> dt.date | None:
    v = db.scalar(f"SELECT max({col}) FROM {table} WHERE icao = :i {extra}", {"i": icao})
    return pd.Timestamp(v).date() if v is not None else None


def backfill(full: bool = False) -> None:
    """Bring every station's history up to date. First run downloads everything since HISTORY_START."""
    for icao, (city, unit) in SEED_STATIONS.items():
        try:
            ensure_station(icao, city, unit)
        except Exception as e:
            log.warning("could not add seed station %s: %s", icao, e)
    for closed in (False, True):
        try:
            discover_events(closed=closed, max_events=settings.market_backfill_days * 60 if closed else 500)
        except Exception as e:
            log.warning("event discovery failed: %s", e)
    start_all = pd.Timestamp(settings.history_start).date()
    today = dt.date.today()
    for s in stations().itertuples():
        obs_from = start_all if full else max(start_all, (_last("observations", "obs_time", s.icao) or start_all)
                                              - dt.timedelta(days=2))
        fc_from = start_all if full else max(start_all, (_last("forecasts", "local_date", s.icao, "AND lead = 'd1'")
                                                         or start_all) - dt.timedelta(days=3))
        log.info("updating %s: observations from %s, forecasts from %s", s.icao, obs_from, fc_from)
        try:
            update_observations(s.icao, s.timezone, obs_from, today)
        except Exception as e:
            log.warning("observations failed for %s: %s", s.icao, e)
        try:
            update_archived_forecasts(s.icao, s.lat, s.lon, s.timezone, fc_from, today)
        except Exception as e:
            log.warning("archived forecasts failed for %s: %s", s.icao, e)
    try:
        backfill_price_history(limit=20000)  # first run: every settled market's price history
    except Exception as e:
        log.warning("price history backfill failed: %s", e)
    update_live_forecasts()
