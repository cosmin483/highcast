"""Turns stored forecasts and observations into one row per (station, day) for the models.

Features for day D at a station:
- fc_<model>:   each weather model's forecast maximum for D, issued ~24 hours ahead
- ens_mean:     average of the available model forecasts
- ens_spread:   how much the models disagree (standard deviation)
- n_models:     how many models had a forecast
- doy_sin/cos:  time of year, as a smooth cycle (Dec 31 sits next to Jan 1)
- recent_bias:  how much the forecasts missed by at this station over days D-9..D-2
                (D-1 isn't over yet when we predict D, so it is never used)
Target: high_c, the highest temperature actually observed at the station that local day.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import db
from .config import settings

NUMERIC = ["ens_mean", "ens_spread", "n_models", "doy_sin", "doy_cos", "recent_bias"]


def model_columns() -> list[str]:
    return [f"fc_{m}" for m in settings.weather_models]


def feature_columns() -> list[str]:
    return model_columns() + NUMERIC


def _forecast_wide(lead: str) -> pd.DataFrame:
    fc = db.read("SELECT icao, local_date, model, tmax_c FROM forecasts WHERE lead = :l", {"l": lead})
    cols = model_columns()
    if fc.empty:
        return pd.DataFrame(columns=["icao", "local_date"] + cols)
    wide = fc.pivot_table(index=["icao", "local_date"], columns="model", values="tmax_c").reset_index()
    wide.columns = [c if c in ("icao", "local_date") else f"fc_{c}" for c in wide.columns]
    for c in cols:
        if c not in wide.columns:
            wide[c] = np.nan
    return wide[["icao", "local_date"] + cols]


def _add_basic(df: pd.DataFrame) -> pd.DataFrame:
    cols = model_columns()
    df = df.copy()
    df["local_date"] = pd.to_datetime(df["local_date"]).dt.date
    df["ens_mean"] = df[cols].mean(axis=1, skipna=True)
    df["ens_spread"] = df[cols].std(axis=1, ddof=0, skipna=True).fillna(0.0)
    df["n_models"] = df[cols].notna().sum(axis=1)
    doy = pd.to_datetime(df["local_date"]).dt.dayofyear
    df["doy_sin"] = np.sin(2 * np.pi * doy / 365.25)
    df["doy_cos"] = np.cos(2 * np.pi * doy / 365.25)
    return df


def _recent_bias(errors: pd.DataFrame, targets: pd.DataFrame) -> pd.Series:
    """Mean forecast error over D-9..D-2 for every (icao, local_date) in targets."""
    out = pd.Series(0.0, index=targets.index)
    if errors.empty:
        return out
    for icao, grp in targets.groupby("icao"):
        e = errors[errors["icao"] == icao]
        if e.empty:
            continue
        s = pd.Series(e["err"].values, index=pd.to_datetime(e["local_date"])).sort_index()
        s = s[~s.index.duplicated()]
        last = max(s.index.max(), pd.to_datetime(grp["local_date"]).max())
        daily = s.reindex(pd.date_range(s.index.min(), last, freq="D"))
        rolled = daily.rolling(8, min_periods=3).mean().shift(2)
        vals = rolled.reindex(pd.to_datetime(grp["local_date"])).fillna(0.0).values
        out.loc[grp.index] = vals
    return out


def _errors(train: pd.DataFrame) -> pd.DataFrame:
    e = train.dropna(subset=["high_c", "ens_mean"])
    return pd.DataFrame({"icao": e["icao"], "local_date": e["local_date"], "err": e["high_c"] - e["ens_mean"]})


def training_frame() -> pd.DataFrame:
    """Every past (station, day) with both a day-ahead forecast and a complete observed high."""
    wide = _forecast_wide("d1")
    highs = db.read("SELECT icao, local_date, high_c FROM daily_highs WHERE complete")
    if wide.empty or highs.empty:
        return pd.DataFrame(columns=["icao", "local_date", "high_c"] + feature_columns())
    highs["local_date"] = pd.to_datetime(highs["local_date"]).dt.date
    df = _add_basic(wide).merge(highs, on=["icao", "local_date"], how="inner")
    df = df[df["n_models"] > 0].reset_index(drop=True)
    df["recent_bias"] = _recent_bias(_errors(df), df)
    return df.sort_values(["local_date", "icao"]).reset_index(drop=True)


def live_rows(targets: pd.DataFrame) -> pd.DataFrame:
    """Feature rows for upcoming days. targets: columns icao, local_date."""
    if targets.empty:
        return targets
    live = _forecast_wide("live")
    df = targets[["icao", "local_date"]].copy()
    df["local_date"] = pd.to_datetime(df["local_date"]).dt.date
    if not live.empty:
        live["local_date"] = pd.to_datetime(live["local_date"]).dt.date
    df = df.merge(live, on=["icao", "local_date"], how="left")
    for c in model_columns():
        if c not in df.columns:
            df[c] = np.nan
    df = _add_basic(df)
    df["recent_bias"] = _recent_bias(_errors(training_frame()), df)
    return df


def rows_for(pairs: pd.DataFrame, frame: pd.DataFrame) -> pd.DataFrame:
    """Rows of a feature frame matching (icao, local_date) pairs, in the same order."""
    p = pairs[["icao", "local_date"]].copy()
    p["local_date"] = pd.to_datetime(p["local_date"]).dt.date
    return p.merge(frame, on=["icao", "local_date"], how="left")
