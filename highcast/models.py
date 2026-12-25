"""Model training, evaluation and selection (the machine-learning lifecycle).

Each run:
1. builds the training frame (features.py)
2. holds out the most recent HOLDOUT_DAYS days, which no candidate sees while training
3. trains every candidate on the rest and scores it on the holdout
4. picks the candidate with the best probabilistic score (CRPS)
5. refits that candidate on all the data and saves it as the new champion, with a written report

Every candidate predicts a *distribution*: a most-likely high (mu) and an uncertainty (sigma).
That is what turns a temperature forecast into a probability for each market bucket.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
from dataclasses import dataclass, field
from typing import Any

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import RidgeCV
from sklearn.model_selection import TimeSeriesSplit
from sklearn.pipeline import Pipeline, make_pipeline
from sklearn.preprocessing import OneHotEncoder, OrdinalEncoder, StandardScaler

from . import db, features
from .config import settings
from .markets import Bucket, bucket_probabilities
from .metar import c_to_f, market_reading

log = logging.getLogger(__name__)

CANDIDATES = {
    "raw_ensemble": "Average of the weather models, used as-is (baseline)",
    "best_single": "A single weather model (ECMWF), used as-is (baseline)",
    "ridge": "Ridge regression: a learned linear correction of the forecasts per station",
    "gbm": "Gradient-boosted decision trees (HistGradientBoostingRegressor)",
}
SIGMA_PRIOR_WEIGHT = 30  # days: how strongly a station's uncertainty is pulled toward the overall one


@dataclass
class Bundle:
    version: str
    algorithm: str
    pipeline: Any | None
    sigma_by_station: dict[str, float]
    sigma_global: float
    feature_cols: list[str]
    trained_at: str
    metrics: dict = field(default_factory=dict)


# ---- candidates ----------------------------------------------------------------------

def _build(algorithm: str) -> Any | None:
    model_cols = features.model_columns()
    numeric = model_cols + features.NUMERIC
    if algorithm == "ridge":
        pre = ColumnTransformer([
            ("station", OneHotEncoder(handle_unknown="ignore"), ["icao"]),
            ("num", make_pipeline(SimpleImputer(strategy="median"), StandardScaler()), numeric),
        ])
        return Pipeline([("pre", pre), ("model", RidgeCV(alphas=np.logspace(-2, 3, 12)))])
    if algorithm == "gbm":
        pre = ColumnTransformer([
            ("station", OrdinalEncoder(handle_unknown="use_encoded_value", unknown_value=np.nan), ["icao"]),
            ("num", "passthrough", numeric),
        ])
        gbm = HistGradientBoostingRegressor(
            categorical_features=[0], learning_rate=0.05, max_iter=600, max_leaf_nodes=24,
            min_samples_leaf=30, l2_regularization=1.0, early_stopping=True, validation_fraction=0.15,
            n_iter_no_change=30, random_state=42,
        )
        return Pipeline([("pre", pre), ("model", gbm)])
    return None  # baselines need no fitting


def _baseline_mu(algorithm: str, df: pd.DataFrame) -> np.ndarray:
    if algorithm == "best_single":
        first = features.model_columns()[0]
        return df[first].fillna(df["ens_mean"]).to_numpy(dtype=float)
    return df["ens_mean"].to_numpy(dtype=float)


def _fit_predict(algorithm: str, train: pd.DataFrame, test: pd.DataFrame) -> tuple[Any, np.ndarray]:
    pipe = _build(algorithm)
    if pipe is None:
        return None, _baseline_mu(algorithm, test)
    cols = ["icao"] + features.feature_columns()
    pipe.fit(train[cols], train["high_c"])
    return pipe, pipe.predict(test[cols])


def _out_of_fold_residuals(algorithm: str, df: pd.DataFrame) -> pd.DataFrame:
    """Residuals from predicting each block of days with a model trained only on earlier days."""
    if _build(algorithm) is None:
        mu = _baseline_mu(algorithm, df)
        return pd.DataFrame({"icao": df["icao"], "resid": df["high_c"].to_numpy() - mu})
    dates = np.array(sorted(df["local_date"].unique()))
    parts = []
    for train_idx, test_idx in TimeSeriesSplit(n_splits=6).split(dates):
        # Skip early folds: a model trained on a small slice of history is worse than the one we
        # deploy, and would make the uncertainty estimate too wide.
        if len(train_idx) < 0.45 * len(dates):
            continue
        tr = df[df["local_date"].isin(dates[train_idx])]
        te = df[df["local_date"].isin(dates[test_idx])]
        if len(tr) < 100 or te.empty:
            continue
        _, mu = _fit_predict(algorithm, tr, te)
        parts.append(pd.DataFrame({"icao": te["icao"].values, "resid": te["high_c"].values - mu}))
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["icao", "resid"])


def _sigmas(resid: pd.DataFrame) -> tuple[dict[str, float], float]:
    resid = resid.dropna()
    if resid.empty:
        return {}, 2.0
    global_var = float(np.mean(resid["resid"] ** 2))
    out = {}
    for icao, g in resid.groupby("icao"):
        n = len(g)
        var = float(np.mean(g["resid"] ** 2))
        out[icao] = math.sqrt((n * var + SIGMA_PRIOR_WEIGHT * global_var) / (n + SIGMA_PRIOR_WEIGHT))
    return out, math.sqrt(global_var)


def predict(bundle: Bundle, rows: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    if bundle.pipeline is None:
        mu = _baseline_mu(bundle.algorithm, rows)
    else:
        mu = bundle.pipeline.predict(rows[["icao"] + bundle.feature_cols])
    sigma = np.array([bundle.sigma_by_station.get(i, bundle.sigma_global) for i in rows["icao"]])
    return np.asarray(mu, dtype=float), sigma


# ---- evaluation ------------------------------------------------------------------------

def _phi(z):
    return 0.5 * (1 + np.vectorize(math.erf)(z / math.sqrt(2)))


def crps_normal(y: np.ndarray, mu: np.ndarray, sigma: np.ndarray) -> np.ndarray:
    """Continuous ranked probability score of a normal forecast (lower is better, in °C)."""
    z = (y - mu) / sigma
    pdf = np.exp(-z ** 2 / 2) / math.sqrt(2 * math.pi)
    return sigma * (z * (2 * _phi(z) - 1) + 2 * pdf - 1 / math.sqrt(math.pi))


def _to_unit(c: np.ndarray, units: np.ndarray) -> np.ndarray:
    return np.where(units == "F", c_to_f(c), c)


def _sigma_unit(s: np.ndarray, units: np.ndarray) -> np.ndarray:
    return np.where(units == "F", s * 9 / 5, s)


def evaluate(test: pd.DataFrame, mu: np.ndarray, sigma: np.ndarray, units: pd.Series) -> dict:
    y = test["high_c"].to_numpy(dtype=float)
    ok = ~np.isnan(mu)
    y, mu, sigma, u = y[ok], mu[ok], sigma[ok], units.to_numpy()[ok]
    err = mu - y
    reading = np.array([market_reading(v, unit) for v, unit in zip(y, u)])
    mu_u, sig_u = _to_unit(mu, u), _sigma_unit(sigma, u)
    guess = np.floor(mu_u + 0.5)
    # Probability given to the exact whole-degree reading that happened.
    p_exact = np.array([
        bucket_probabilities(m, s, [Bucket(r, r), Bucket(None, r - 1), Bucket(r + 1, None)])[0]
        for m, s, r in zip(mu_u, sig_u, reading)
    ])
    z = (y - mu) / sigma
    pit = _phi(z)
    # Reliability: 2-degree buckets around each forecast, predicted probability vs did it happen.
    rel_p, rel_hit = [], []
    for m, s, r in zip(mu_u, sig_u, reading):
        start = int(math.floor(m)) - 7
        bs = [Bucket(k, k + 1) for k in range(start, start + 16, 2)]
        ps = bucket_probabilities(m, s, [Bucket(None, start - 1)] + bs + [Bucket(start + 16, None)])[1:-1]
        rel_p += ps
        rel_hit += [b.contains(int(r)) for b in bs]
    rel_p, rel_hit = np.array(rel_p), np.array(rel_hit)
    bins = np.linspace(0, 1, 11)
    reliability = []
    for lo, hi in zip(bins[:-1], bins[1:]):
        m = (rel_p >= lo) & (rel_p < hi if hi < 1 else rel_p <= hi)
        if m.sum() >= 20:
            reliability.append({"predicted": float(rel_p[m].mean()), "observed": float(rel_hit[m].mean()),
                                "n": int(m.sum())})
    return {
        "n": int(ok.sum()),
        "mae_c": float(np.mean(np.abs(err))),
        "rmse_c": float(np.sqrt(np.mean(err ** 2))),
        "bias_c": float(np.mean(err)),
        "crps_c": float(np.mean(crps_normal(y, mu, sigma))),
        "mae_market_deg": float(np.mean(np.abs(guess - reading))),
        "exact_hit": float(np.mean(guess == reading)),
        "within_2deg": float(np.mean(np.abs(guess - reading) <= 2)),
        "log_score_exact": float(np.mean(-np.log(np.clip(p_exact, 1e-6, 1)))),
        "coverage_80": float(np.mean(np.abs(z) <= 1.2816)),
        "pit_hist": np.histogram(pit, bins=10, range=(0, 1))[0].tolist(),
        "reliability": reliability,
    }


def market_comparison(bundle_like: dict, test: pd.DataFrame, start: dt.date) -> dict:
    """Score the model against the market's own prices on settled events in the holdout period.

    The market price used is the last one before 12:00 local time on the day before the event,
    the same moment the model's day-ahead forecast is available.
    """
    events = db.read("""
        SELECT e.event_id, e.icao, e.target_date, e.unit, s.timezone FROM events e JOIN stations s USING (icao)
        WHERE e.closed AND e.winning_label IS NOT NULL AND e.target_date >= :d""", {"d": start})
    if events.empty:
        return {"n_events": 0}
    buckets = db.read("""SELECT b.event_id, b.token_id, b.label, b.lo, b.hi, b.position, b.won
                         FROM buckets b JOIN events e USING (event_id)
                         WHERE e.closed AND e.target_date >= :d ORDER BY b.event_id, b.position""", {"d": start})
    prices = db.read("""SELECT p.token_id, p.ts, p.price FROM prices p JOIN buckets b USING (token_id)
                        JOIN events e USING (event_id)
                        WHERE e.closed AND e.target_date >= :d AND p.source = 'history' AND p.price IS NOT NULL""",
                     {"d": start})
    if prices.empty:
        return {"n_events": 0}
    prices["ts"] = pd.to_datetime(prices["ts"], utc=True)
    test_idx = {(r.icao, r.local_date): i for i, r in enumerate(test.itertuples())}
    mu_all, sig_all = bundle_like["mu"], bundle_like["sigma"]
    rows, bets = [], []
    for ev in events.itertuples():
        i = test_idx.get((ev.icao, pd.Timestamp(ev.target_date).date()))
        if i is None or np.isnan(mu_all[i]):
            continue
        decision = pd.Timestamp(ev.target_date - dt.timedelta(days=1)).tz_localize(ev.timezone) + pd.Timedelta(hours=12)
        bk = buckets[buckets["event_id"] == ev.event_id]
        mkt = []
        for b in bk.itertuples():
            p = prices[(prices["token_id"] == b.token_id) & (prices["ts"] <= decision)]
            mkt.append(float(p.sort_values("ts")["price"].iloc[-1]) if len(p) else np.nan)
        mkt = np.array(mkt)
        if np.isnan(mkt).mean() > 0.2 or not bk["won"].any():
            continue
        mkt = np.nan_to_num(mkt, nan=0.0)
        mkt = mkt / mkt.sum() if mkt.sum() > 0 else mkt
        unit = ev.unit
        m_u = c_to_f(mu_all[i]) if unit == "F" else mu_all[i]
        s_u = sig_all[i] * 9 / 5 if unit == "F" else sig_all[i]
        bl = [Bucket(None if pd.isna(b.lo) else int(b.lo), None if pd.isna(b.hi) else int(b.hi)) for b in bk.itertuples()]
        model_p = np.array(bucket_probabilities(m_u, s_u, bl))
        won = bk["won"].fillna(False).to_numpy(dtype=bool)
        rows.append({
            "model_ll": -math.log(max(model_p[won].sum(), 1e-6)),
            "market_ll": -math.log(max(mkt[won].sum(), 1e-6)),
            "model_brier": float(np.sum((model_p - won) ** 2)),
            "market_brier": float(np.sum((mkt - won) ** 2)),
        })
        # Backtest of the paper-trading rule, paying the price plus a 1¢ spread.
        cost = np.clip(mkt + 0.01, 0.01, 0.99)
        edge = model_p - cost
        j = int(np.argmax(edge))
        if edge[j] >= settings.min_edge and model_p[j] >= settings.min_model_prob:
            stake = settings.stake_usd
            bets.append(stake / cost[j] - stake if won[j] else -stake)
    if not rows:
        return {"n_events": 0}
    r = pd.DataFrame(rows)
    return {
        "n_events": len(r),
        "model_log_loss": float(r["model_ll"].mean()),
        "market_log_loss": float(r["market_ll"].mean()),
        "model_brier": float(r["model_brier"].mean()),
        "market_brier": float(r["market_brier"].mean()),
        "backtest_bets": len(bets),
        "backtest_wins": int(sum(1 for b in bets if b > 0)),
        "backtest_pnl": float(sum(bets)),
        "backtest_roi": float(sum(bets) / (len(bets) * settings.stake_usd)) if bets else None,
    }


# ---- training run -----------------------------------------------------------------------

def _units(df: pd.DataFrame) -> pd.Series:
    st = db.read("SELECT icao, unit FROM stations")
    m = dict(zip(st["icao"], st["unit"]))
    return df["icao"].map(m).fillna("F")


def train_and_select(min_rows: int = 200) -> dict:
    with db.pipeline_run("train") as run:
        df = features.training_frame()
        run["rows_in"] = len(df)
        if len(df) < min_rows or df["local_date"].nunique() < 30:
            run["details"]["skipped"] = f"only {len(df)} rows; need {min_rows} over 30+ days"
            log.warning("not enough data to train yet (%d rows)", len(df))
            return {"skipped": True, "rows": len(df)}

        last = max(df["local_date"])
        cutoff = last - dt.timedelta(days=settings.holdout_days)
        train, test = df[df["local_date"] <= cutoff], df[df["local_date"] > cutoff]
        if len(test) < 50 or len(train) < min_rows // 2:  # short history: hold out the last 20% of days
            dates = sorted(df["local_date"].unique())
            cutoff = dates[int(len(dates) * 0.8)]
            train, test = df[df["local_date"] <= cutoff], df[df["local_date"] > cutoff]
        units = _units(test)

        results, holdout = {}, {}
        for algo in CANDIDATES:
            _, mu = _fit_predict(algo, train, test)
            sig_map, sig_g = _sigmas(_out_of_fold_residuals(algo, train))
            sigma = np.array([sig_map.get(i, sig_g) for i in test["icao"]])
            holdout[algo] = (mu, sigma)
            metrics = evaluate(test, mu, sigma, units)
            metrics["market"] = market_comparison({"mu": mu, "sigma": sigma}, test.reset_index(drop=True),
                                                  min(test["local_date"]))
            results[algo] = metrics
            log.info("%-13s CRPS %.3f °C  MAE %.2f °C  exact %.0f%%", algo, metrics["crps_c"], metrics["mae_c"],
                     100 * metrics["exact_hit"])

        best = min(results, key=lambda a: results[a]["crps_c"])
        # Refit the winner on everything, including the holdout, for live use.
        pipe = _build(best)
        if pipe is not None:
            pipe.fit(df[["icao"] + features.feature_columns()], df["high_c"])
        sig_map, sig_g = _sigmas(_out_of_fold_residuals(best, df))
        now = pd.Timestamp.now(tz="UTC")
        version = f"{now:%Y%m%d-%H%M}-{best}"
        bundle = Bundle(version, best, pipe, sig_map, sig_g, features.feature_columns(), now.isoformat(), results[best])
        settings.models_dir.mkdir(parents=True, exist_ok=True)
        joblib.dump(bundle, settings.models_dir / f"{version}.joblib")

        previous = db.read("SELECT version, metrics FROM model_runs WHERE champion")
        db.execute("UPDATE model_runs SET champion = FALSE WHERE champion")
        db.execute(
            """INSERT INTO model_runs (version, trained_at, algorithm, champion, n_train, n_test, metrics, comparison, notes)
               VALUES (:v, :t, :a, TRUE, :ntr, :nte, CAST(:m AS JSONB), CAST(:c AS JSONB), :notes)""",
            {"v": version, "t": now, "a": best, "ntr": len(train), "nte": len(test),
             "m": json.dumps(results[best]), "c": json.dumps(results),
             "notes": f"holdout {min(test['local_date'])} to {max(test['local_date'])}"},
        )
        mu, sigma = holdout[best]
        db.upsert("evaluations", [
            {"model_version": version, "icao": r.icao, "local_date": r.local_date, "mu_c": float(m),
             "sigma_c": float(s), "high_c": float(r.high_c)}
            for r, m, s in zip(test.itertuples(), mu, sigma) if not np.isnan(m)
        ], ["model_version", "icao", "local_date"])
        write_report(version, best, results, train, test, previous)
        run["rows_out"] = len(df)
        run["details"].update({"version": version, "best": best, "crps": results[best]["crps_c"]})
        _cache.clear()
        return {"version": version, "best": best, "results": results}


# ---- champion loading ----------------------------------------------------------------------

_cache: dict[str, Bundle] = {}


def champion() -> Bundle | None:
    version = db.scalar("SELECT version FROM model_runs WHERE champion ORDER BY trained_at DESC LIMIT 1")
    if not version:
        return None
    if version not in _cache:
        path = settings.models_dir / f"{version}.joblib"
        if not path.exists():
            log.error("champion model file %s is missing", path)
            return None
        _cache.clear()
        _cache[version] = joblib.load(path)
    return _cache[version]


# ---- written report (evidence for the model documentation) -----------------------------------

def write_report(version: str, best: str, results: dict, train: pd.DataFrame, test: pd.DataFrame,
                 previous: pd.DataFrame) -> None:
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Model report {version}",
        "",
        f"Trained {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC on {len(train):,} station-days "
        f"({min(train['local_date'])} to {max(train['local_date'])}), "
        f"evaluated on {len(test):,} later station-days it never saw ({min(test['local_date'])} to "
        f"{max(test['local_date'])}), across {test['icao'].nunique()} stations.",
        "",
        f"**Chosen model: {best}** — {CANDIDATES[best]}.",
        "",
        "## Candidates on the holdout period",
        "",
        "| Model | CRPS °C | MAE °C | Bias °C | Exact whole degree | Within 2° | 80% interval coverage |",
        "|---|---|---|---|---|---|---|",
    ]
    for algo, m in sorted(results.items(), key=lambda kv: kv[1]["crps_c"]):
        lines.append(
            f"| {algo}{' (chosen)' if algo == best else ''} | {m['crps_c']:.3f} | {m['mae_c']:.2f} | "
            f"{m['bias_c']:+.2f} | {100 * m['exact_hit']:.0f}% | {100 * m['within_2deg']:.0f}% | "
            f"{100 * m['coverage_80']:.0f}% |"
        )
    mk = results[best].get("market", {})
    lines += ["", "## Against the market", ""]
    if mk.get("n_events"):
        lines += [
            f"On {mk['n_events']} settled markets in the holdout period, priced at 12:00 local time the day before:",
            "",
            "| | Model | Market |", "|---|---|---|",
            f"| Log loss (lower is better) | {mk['model_log_loss']:.3f} | {mk['market_log_loss']:.3f} |",
            f"| Brier score (lower is better) | {mk['model_brier']:.3f} | {mk['market_brier']:.3f} |",
            "",
            f"Backtest of the paper-trading rule (edge ≥ {settings.min_edge:.0%}, ${settings.stake_usd:.0f} per bet): "
            f"{mk['backtest_bets']} bets, {mk['backtest_wins']} won, P&L ${mk['backtest_pnl']:+.2f}"
            + (f" (ROI {mk['backtest_roi']:+.1%})." if mk.get("backtest_roi") is not None else "."),
        ]
    else:
        lines.append("No settled markets with price history in the holdout period yet.")
    if not previous.empty:
        prev = previous.iloc[0]
        pm = prev["metrics"] if isinstance(prev["metrics"], dict) else json.loads(prev["metrics"])
        lines += ["", "## Compared with the previous champion", "",
                  f"Previous champion {prev['version']} scored CRPS {pm.get('crps_c', float('nan')):.3f} °C on its own "
                  f"holdout; this run's winner scores {results[best]['crps_c']:.3f} °C. The holdout windows differ, "
                  "so read this as a trend rather than a head-to-head."]
    lines += [
        "", "## What the numbers mean", "",
        "- **CRPS**: how far the whole forecast distribution was from what happened, in °C. It rewards being "
        "close *and* honest about uncertainty. Used to choose the model.",
        "- **MAE**: average miss of the single most likely value.",
        "- **Bias**: average signed miss; positive means forecasts ran warm.",
        "- **Exact whole degree**: how often the rounded forecast equalled the official reading.",
        "- **80% interval coverage**: should be close to 80%. Much lower means the model is overconfident.",
        "- **Log loss / Brier**: how much probability the model and the market put on the bucket that won.",
        "",
        "## Limitations", "",
        "- Training uses forecasts archived about 24 hours before each hour; live predictions use the latest run, "
        "which can be a little more accurate.",
        "- Uncertainty is one number per station, so it does not yet widen on days when the models disagree.",
        "- Archived forecasts only go back to early 2024, so rare extremes are underrepresented.",
    ]
    (settings.reports_dir / f"model-{version}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
