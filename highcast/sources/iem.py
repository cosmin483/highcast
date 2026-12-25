"""Iowa Environmental Mesonet (IEM): archive of routine METAR reports from airport stations.

The markets resolve on these same reports, so they are the ground truth for training and settling.
"""
from __future__ import annotations

import datetime as dt
import io
import logging

import pandas as pd

from ..config import settings
from ..http import get_text

log = logging.getLogger(__name__)


def _ids(icao: str) -> list[str]:
    # IEM stores contiguous-US stations without the leading K (KDAL -> DAL).
    return [icao[1:], icao] if len(icao) == 4 and icao.startswith("K") else [icao]


def fetch_metars(icao: str, start: dt.date, end: dt.date) -> pd.DataFrame:
    """Routine METARs between start and end (inclusive), with obs_time in UTC."""
    for station_id in _ids(icao):
        text = get_text(settings.iem_asos, {
            "station": station_id, "data": "metar",
            "year1": start.year, "month1": start.month, "day1": start.day,
            "year2": (end + dt.timedelta(days=1)).year, "month2": (end + dt.timedelta(days=1)).month,
            "day2": (end + dt.timedelta(days=1)).day,
            "tz": "Etc/UTC", "format": "onlycomma", "latlon": "yes", "missing": "empty", "trace": "empty",
            "direct": "no", "report_type": "3",
        })
        df = pd.read_csv(io.StringIO(text), dtype=str)
        if "metar" in df.columns and len(df):
            df["obs_time"] = pd.to_datetime(df["valid"], utc=True, errors="coerce")
            for col in ("lat", "lon"):
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce")
            return df.dropna(subset=["obs_time"])
    return pd.DataFrame(columns=["obs_time", "metar", "lat", "lon"])


def station_location(icao: str) -> tuple[float, float] | None:
    today = dt.date.today()
    df = fetch_metars(icao, today - dt.timedelta(days=3), today)
    if df.empty or "lat" not in df.columns:
        return None
    row = df.dropna(subset=["lat", "lon"]).head(1)
    if row.empty:
        return None
    return float(row["lat"].iloc[0]), float(row["lon"].iloc[0])
