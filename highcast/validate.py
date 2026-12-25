"""Data validation. Each check returns the clean rows plus a count of rejected rows per reason,
so every pipeline run can report exactly what it threw away and why."""
from __future__ import annotations

from collections import Counter

import pandas as pd

TEMP_MIN_C, TEMP_MAX_C = -60.0, 60.0
SPIKE_C = 12.0  # an observation this far from both neighbours (within 3h) is treated as an error
MIN_HOURS_FOR_DAY = 18  # hours of the local day that need an observation for a "complete" daily high


def observations(df: pd.DataFrame) -> tuple[pd.DataFrame, Counter]:
    """Expects columns icao, obs_time (UTC), temp_c, precise, raw."""
    rejected: Counter = Counter()
    if df.empty:
        return df, rejected
    now = pd.Timestamp.now(tz="UTC")

    mask = df["temp_c"].isna()
    rejected["no temperature"] += int(mask.sum())
    df = df[~mask]

    mask = (df["temp_c"] < TEMP_MIN_C) | (df["temp_c"] > TEMP_MAX_C)
    rejected["outside -60..60 °C"] += int(mask.sum())
    df = df[~mask]

    mask = df["obs_time"] > now + pd.Timedelta(minutes=15)
    rejected["timestamp in the future"] += int(mask.sum())
    df = df[~mask]

    before = len(df)
    # Keep the precise (T-group) reading when two reports share a timestamp, e.g. a correction.
    df = df.sort_values(["icao", "obs_time", "precise"]).drop_duplicates(["icao", "obs_time"], keep="last")
    rejected["duplicate timestamp"] += before - len(df)

    # Isolated spikes: far from both the previous and the next report of the same station.
    df = df.sort_values(["icao", "obs_time"]).reset_index(drop=True)
    g = df.groupby("icao")
    prev_t, next_t = g["temp_c"].shift(1), g["temp_c"].shift(-1)
    prev_dt = df["obs_time"] - g["obs_time"].shift(1)
    next_dt = g["obs_time"].shift(-1) - df["obs_time"]
    close = (prev_dt <= pd.Timedelta(hours=3)) & (next_dt <= pd.Timedelta(hours=3))
    spike = close & ((df["temp_c"] - prev_t).abs() > SPIKE_C) & ((df["temp_c"] - next_t).abs() > SPIKE_C)
    rejected["isolated spike"] += int(spike.sum())
    df = df[~spike]

    return df, rejected


def daily_highs(obs: pd.DataFrame, tz: str) -> pd.DataFrame:
    """Highest temperature per local calendar day, flagged complete when the day is well covered."""
    if obs.empty:
        return pd.DataFrame(columns=["local_date", "high_c", "n_obs", "complete"])
    local = obs["obs_time"].dt.tz_convert(tz)
    frame = pd.DataFrame({"local_date": local.dt.date, "hour": local.dt.hour, "temp_c": obs["temp_c"].values})
    agg = frame.groupby("local_date").agg(
        high_c=("temp_c", "max"), n_obs=("temp_c", "size"), hours=("hour", "nunique")
    ).reset_index()
    agg["complete"] = agg["hours"] >= MIN_HOURS_FOR_DAY
    return agg.drop(columns="hours")


def forecasts(df: pd.DataFrame) -> tuple[pd.DataFrame, Counter]:
    rejected: Counter = Counter()
    if df.empty:
        return df, rejected
    mask = df["tmax_c"].isna()
    rejected["missing value"] += int(mask.sum())
    df = df[~mask]
    mask = (df["tmax_c"] < TEMP_MIN_C) | (df["tmax_c"] > TEMP_MAX_C)
    rejected["outside -60..60 °C"] += int(mask.sum())
    return df[~mask], rejected


def buckets_cover_everything(buckets: list) -> bool:
    """True when the event's buckets are open at both ends and leave no gaps."""
    if not buckets:
        return False
    closed = sorted((b for b in buckets if b.lo is not None and b.hi is not None), key=lambda b: b.lo)
    lows = [b for b in buckets if b.lo is None]
    highs = [b for b in buckets if b.hi is None]
    if len(lows) != 1 or len(highs) != 1:
        return False
    edges = [lows[0].hi] + [x for b in closed for x in (b.lo, b.hi)] + [highs[0].lo]
    # lows.hi + 1 == first.lo, each hi + 1 == next lo, last.hi + 1 == highs.lo
    return all(edges[i] + 1 == edges[i + 1] for i in range(0, len(edges) - 1, 2))
