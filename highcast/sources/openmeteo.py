"""Open-Meteo: archived day-ahead forecasts (for training) and the latest forecasts (for live use).

Data © Open-Meteo.com, CC BY 4.0. No API key; free for non-commercial use.
"""
from __future__ import annotations

import datetime as dt
import logging

import pandas as pd

from ..config import settings
from ..http import get_json

log = logging.getLogger(__name__)

MIN_HOURS = 20  # a day's maximum needs most of its hours


def station_timezone(lat: float, lon: float) -> str:
    data = get_json(settings.open_meteo_forecast, {
        "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 1, "hourly": "temperature_2m",
    })
    return data.get("timezone") or "UTC"


def _daily_max(data: dict, variable: str, models: list[str]) -> pd.DataFrame:
    hourly = data.get("hourly") or {}
    times = pd.to_datetime(pd.Series(hourly.get("time", [])))
    rows = []
    for model in models:
        key = f"{variable}_{model}" if f"{variable}_{model}" in hourly else (variable if len(models) == 1 else None)
        if key is None or key not in hourly:
            continue
        frame = pd.DataFrame({"time": times, "t": pd.to_numeric(pd.Series(hourly[key]), errors="coerce")})
        frame["local_date"] = frame["time"].dt.date
        agg = frame.groupby("local_date")["t"].agg(["max", "count"]).reset_index()
        agg = agg[agg["count"] >= MIN_HOURS]
        for r in agg.itertuples():
            rows.append({"local_date": r.local_date, "model": model, "tmax_c": float(r.max)})
    return pd.DataFrame(rows, columns=["local_date", "model", "tmax_c"])


def archived_day_ahead(lat: float, lon: float, tz: str, start: dt.date, end: dt.date,
                       models: list[str] | None = None) -> pd.DataFrame:
    """Daily max of each model's forecast made 24 hours before each hour ('previous_day1')."""
    models = models or settings.weather_models
    var = "temperature_2m_previous_day1"
    data = get_json(settings.open_meteo_previous, {
        "latitude": lat, "longitude": lon, "timezone": tz, "hourly": var, "models": ",".join(models),
        "start_date": start.isoformat(), "end_date": end.isoformat(),
    }, timeout=90)
    return _daily_max(data, var, models)


def live_forecast(lat: float, lon: float, tz: str, models: list[str] | None = None, days: int = 3) -> pd.DataFrame:
    """Daily max of each model's latest run for today and the next days."""
    models = models or settings.weather_models
    data = get_json(settings.open_meteo_forecast, {
        "latitude": lat, "longitude": lon, "timezone": tz, "hourly": "temperature_2m",
        "models": ",".join(models), "forecast_days": days,
    })
    return _daily_max(data, "temperature_2m", models)
