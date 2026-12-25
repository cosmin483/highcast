"""Queries behind each dashboard page, shaped for display (units, rounding, plain-language text)."""
from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any

import pandas as pd

from .. import db, models
from ..config import settings
from ..metar import c_to_f, market_reading

Z80 = 1.2816  # half-width of an 80% interval, in standard deviations


def _j(v: Any) -> Any:
    return v if isinstance(v, (dict, list)) or v is None else json.loads(v)


def to_unit(c: float, unit: str) -> float:
    return c_to_f(c) if unit == "F" else c


def short_label(label: str) -> str:
    """Compact label for the narrow bars: '48' for 48-49°F, '≤47' and '66+' at the ends."""
    from ..markets import parse_bucket
    b = parse_bucket(label)
    if b is None:
        return label
    if b.lo is None:
        return f"≤{b.hi}"
    if b.hi is None:
        return f"{b.lo}+"
    return f"{b.lo}"


def nice_date(d: dt.date) -> str:
    return f"{d:%A} {d.day} {d:%B}"


# ---- overview ---------------------------------------------------------------------------------

def upcoming() -> list[dict]:
    rows = db.read("""
        SELECT e.event_id, e.city, e.icao, e.target_date, e.unit, e.slug, s.timezone,
               p.model_version, p.made_at, p.mu_c, p.sigma_c, p.probs, p.market_probs
        FROM events e JOIN stations s USING (icao)
        LEFT JOIN LATERAL (SELECT * FROM predictions p WHERE p.event_id = e.event_id
                           ORDER BY made_at DESC LIMIT 1) p ON TRUE
        WHERE NOT e.closed AND e.target_date >= CURRENT_DATE - 1
        ORDER BY e.target_date, e.city""")
    if rows.empty:
        return []
    buckets = db.read("SELECT event_id, token_id, label, position FROM buckets WHERE event_id = ANY(:e) ORDER BY position",
                      {"e": rows["event_id"].tolist()})
    bets = db.read("SELECT event_id, label, price, p_model FROM paper_bets WHERE event_id = ANY(:e)",
                   {"e": rows["event_id"].tolist()})
    bet_map = {b.event_id: b for b in bets.itertuples()}
    now = pd.Timestamp.now(tz="UTC")
    out = []
    for r in rows.itertuples():
        local_today = now.tz_convert(r.timezone).date()
        if r.target_date <= local_today:  # already under way: the model only forecasts days ahead
            continue
        bk = buckets[buckets["event_id"] == r.event_id]
        probs, market = _j(r.probs) or {}, _j(r.market_probs) or {}
        strip = [{"label": short_label(b.label), "full": b.label, "model": float(probs.get(b.token_id, 0)),
                  "market": float(market[b.token_id]) if b.token_id in market else None} for b in bk.itertuples()]
        item = {"event_id": r.event_id, "city": r.city, "icao": r.icao, "date": r.target_date,
                "date_label": nice_date(r.target_date), "unit": r.unit, "strip": strip,
                "in_progress": r.target_date == local_today, "has_prediction": not pd.isna(r.mu_c),
                "polymarket_url": f"https://polymarket.com/event/{r.slug}" if r.slug else None}
        if item["has_prediction"]:
            mu = to_unit(r.mu_c, r.unit)
            half = Z80 * r.sigma_c * (9 / 5 if r.unit == "F" else 1)
            item.update({"forecast": round(mu), "low": math.floor(mu - half + 0.5), "high": math.ceil(mu + half - 0.5)})
            m_top = max(strip, key=lambda s: s["model"])
            c_top = max((s for s in strip if s["market"] is not None), key=lambda s: s["market"], default=None)
            if c_top is None:
                verdict = f"We think {m_top['full']} is most likely ({m_top['model']:.0%}). No market prices yet."
            elif c_top["full"] == m_top["full"]:
                verdict = (f"We agree with the crowd: {m_top['full']} is most likely "
                           f"({m_top['model']:.0%} for us, {c_top['market']:.0%} for the market).")
            else:
                verdict = (f"We favour {m_top['full']} ({m_top['model']:.0%}). "
                           f"The crowd favours {c_top['full']} ({c_top['market']:.0%}).")
            item["verdict"] = verdict
        bet = bet_map.get(r.event_id)
        if bet:
            item["bet"] = {"label": bet.label, "price": float(bet.price), "p": float(bet.p_model)}
        out.append(item)
    # One date per city: the nearest one that hasn't started, else today's.
    return out


def headline() -> dict:
    champ = db.read("SELECT version, trained_at, algorithm, metrics FROM model_runs WHERE champion LIMIT 1")
    live = live_track_record()
    out = {"model": None, "live": live, "last_update": db.scalar(
        "SELECT max(finished_at) FROM pipeline_runs WHERE ok AND job IN ('refresh_prices', 'live_forecasts')")}
    if not champ.empty:
        c = champ.iloc[0]
        out["model"] = {"version": c["version"], "trained_at": c["trained_at"], "algorithm": c["algorithm"],
                        "name": models.CANDIDATES.get(c["algorithm"], c["algorithm"]), "metrics": _j(c["metrics"])}
    return out


def live_track_record() -> dict:
    """How the live predictions (made before each day started) compare with what was observed."""
    df = db.read("""
        SELECT DISTINCT ON (e.event_id) e.unit, p.mu_c, d.high_c
        FROM predictions p JOIN events e USING (event_id)
        JOIN daily_highs d ON d.icao = e.icao AND d.local_date = e.target_date AND d.complete
        ORDER BY e.event_id, p.made_at DESC""")
    if df.empty:
        return {"n": 0}
    guess = [round(to_unit(m, u)) for m, u in zip(df["mu_c"], df["unit"])]
    actual = [market_reading(h, u) for h, u in zip(df["high_c"], df["unit"])]
    diffs = [abs(g - a) for g, a in zip(guess, actual)]
    return {"n": len(df), "exact": sum(d == 0 for d in diffs) / len(df), "within_2": sum(d <= 2 for d in diffs) / len(df),
            "mae_c": float((df["mu_c"] - df["high_c"]).abs().mean())}


# ---- city ---------------------------------------------------------------------------------------

def city(icao: str) -> dict | None:
    st = db.read("SELECT * FROM stations WHERE icao = :i", {"i": icao})
    if st.empty:
        return None
    s = st.iloc[0]
    since = dt.date.today() - dt.timedelta(days=90)
    # Out-of-sample forecasts: holdout predictions from training runs, then live predictions.
    ev = db.read("""
        SELECT DISTINCT ON (local_date) local_date, mu_c, sigma_c FROM evaluations
        WHERE icao = :i AND local_date >= :d ORDER BY local_date, model_version DESC""", {"i": icao, "d": since})
    live = db.read("""
        SELECT DISTINCT ON (e.target_date) e.target_date AS local_date, p.mu_c, p.sigma_c
        FROM predictions p JOIN events e USING (event_id)
        WHERE e.icao = :i AND e.target_date >= :d ORDER BY e.target_date, p.made_at DESC""", {"i": icao, "d": since})
    fc = pd.concat([ev, live]).drop_duplicates("local_date", keep="last") if not live.empty else ev
    highs = db.read("SELECT local_date, high_c FROM daily_highs WHERE icao = :i AND local_date >= :d AND complete",
                    {"i": icao, "d": since})
    df = highs.merge(fc, on="local_date", how="outer").sort_values("local_date")
    u = s["unit"]
    k = 9 / 5 if u == "F" else 1
    series = []
    for r in df.itertuples():
        series.append({
            "date": str(r.local_date),
            "actual": None if pd.isna(r.high_c) else market_reading(r.high_c, u),
            "forecast": None if pd.isna(r.mu_c) else round(to_unit(r.mu_c, u), 1),
            "lo": None if pd.isna(r.mu_c) else round(to_unit(r.mu_c, u) - Z80 * r.sigma_c * k, 1),
            "hi": None if pd.isna(r.mu_c) else round(to_unit(r.mu_c, u) + Z80 * r.sigma_c * k, 1),
        })
    both = [x for x in series if x["actual"] is not None and x["forecast"] is not None]
    recent = list(reversed(both[-14:]))
    for x in recent:
        x["off"] = round(x["forecast"]) - x["actual"]
        x["date_label"] = nice_date(dt.date.fromisoformat(x["date"]))
    summary = None
    if both:
        offs = [abs(round(x["forecast"]) - x["actual"]) for x in both]
        summary = {"n": len(both), "within_2": sum(o <= 2 for o in offs) / len(offs),
                   "avg_miss": sum(offs) / len(offs),
                   "inside_band": sum(x["lo"] <= x["actual"] <= x["hi"] for x in both) / len(both)}
    return {"station": s.to_dict(), "series": series, "recent": recent, "summary": summary, "unit": u}


# ---- accuracy -------------------------------------------------------------------------------------

def accuracy() -> dict:
    runs = db.read("SELECT version, trained_at, algorithm, champion, n_train, n_test, metrics, comparison, notes "
                   "FROM model_runs ORDER BY trained_at")
    if runs.empty:
        return {"runs": []}
    champ = runs[runs["champion"]].iloc[-1] if runs["champion"].any() else runs.iloc[-1]
    comparison = _j(champ["comparison"]) or {}
    candidates = []
    for algo, m in sorted(comparison.items(), key=lambda kv: kv[1]["crps_c"]):
        candidates.append({"algo": algo, "name": models.CANDIDATES.get(algo, algo), "chosen": algo == champ["algorithm"],
                           **m})
    history = [{"date": str(pd.Timestamp(r.trained_at).date()), "crps": _j(r.metrics)["crps_c"],
                "algo": r.algorithm, "version": r.version} for r in runs.itertuples()]
    report = settings.reports_dir / f"model-{champ['version']}.md"
    return {"champion": champ.to_dict() | {"metrics": _j(champ["metrics"])}, "candidates": candidates,
            "history": history, "live": live_track_record(),
            "report_name": report.name if report.exists() else None}


# ---- paper bets ------------------------------------------------------------------------------------

def bets() -> dict:
    df = db.read("""
        SELECT pb.*, e.city, e.target_date, e.winning_label FROM paper_bets pb JOIN events e USING (event_id)
        ORDER BY pb.placed_at DESC""")
    settled = df[df["status"].isin(["won", "lost"])].sort_values("settled_at")
    curve = []
    total = settings.start_bankroll
    for r in settled.itertuples():
        total += r.pnl
        curve.append({"t": pd.Timestamp(r.settled_at).isoformat(), "v": round(total, 2)})
    stats = {
        "bankroll": total, "start": settings.start_bankroll, "stake": settings.stake_usd, "n": len(df), "open": int((df["status"] == "open").sum()),
        "settled": len(settled), "won": int((settled["status"] == "won").sum()),
        "pnl": float(settled["pnl"].sum()) if len(settled) else 0.0,
        "staked": float(settled["stake"].sum()) if len(settled) else 0.0,
        "implied_wins": float(settled["price"].sum()) if len(settled) else 0.0,
        "expected_wins": float(settled["p_model"].sum()) if len(settled) else 0.0,
    }
    rows = []
    for r in df.itertuples():
        rows.append({"city": r.city, "date_label": nice_date(r.target_date), "label": r.label, "price": r.price,
                     "p": r.p_model, "status": r.status, "pnl": None if pd.isna(r.pnl) else r.pnl,
                     "winner": r.winning_label})
    return {"stats": stats, "curve": curve, "rows": rows}


# ---- data pipeline -----------------------------------------------------------------------------------

JOB_NAMES = {
    "discover_open_events": "Find upcoming markets", "discover_closed_events": "Collect settled markets",
    "refresh_prices": "Market prices", "backfill_price_history": "Market price history",
    "observations": "Airport observations", "archived_forecasts": "Archived forecasts",
    "live_forecasts": "Latest forecasts", "predict": "Predictions", "settle": "Settle paper bets",
    "train": "Train and choose a model",
}


def pipeline() -> dict:
    latest = db.read("""
        SELECT DISTINCT ON (job) job, started_at, finished_at, ok, rows_in, rows_out, rejected, details
        FROM pipeline_runs ORDER BY job, started_at DESC""")
    jobs = []
    for r in latest.itertuples():
        d = _j(r.details) or {}
        jobs.append({"job": r.job, "name": JOB_NAMES.get(r.job, r.job), "ok": r.ok, "started_at": r.started_at,
                     "rows_in": r.rows_in, "rows_out": r.rows_out, "rejected": r.rejected, "error": d.get("error"),
                     "seconds": d.get("seconds")})
    jobs.sort(key=lambda j: list(JOB_NAMES).index(j["job"]) if j["job"] in JOB_NAMES else 99)
    week = db.read("""SELECT details FROM pipeline_runs WHERE started_at > now() - interval '7 days'
                      AND details ? 'rejected_by_reason'""")
    reasons: dict[str, int] = {}
    for d in week["details"]:
        for k, v in (_j(d).get("rejected_by_reason") or {}).items():
            reasons[k] = reasons.get(k, 0) + int(v)
    totals = db.read("""SELECT count(*) AS runs, count(*) FILTER (WHERE ok) AS ok, coalesce(sum(rows_out), 0) AS rows
                        FROM pipeline_runs WHERE started_at > now() - interval '7 days'""").iloc[0].to_dict()
    freshness = db.read("""
        SELECT s.icao, s.city,
          (SELECT max(obs_time) FROM observations o WHERE o.icao = s.icao) AS last_obs,
          (SELECT max(fetched_at) FROM forecasts f WHERE f.icao = s.icao AND f.lead = 'live') AS last_forecast,
          (SELECT count(*) FROM daily_highs d WHERE d.icao = s.icao AND d.complete) AS days
        FROM stations s ORDER BY s.city""").to_dict("records")
    counts = {t: db.scalar(f"SELECT count(*) FROM {t}") for t in
              ("stations", "events", "observations", "daily_highs", "forecasts", "prices")}
    recent = db.read("""SELECT job, started_at, ok, rows_out, rejected FROM pipeline_runs
                        ORDER BY started_at DESC LIMIT 40""").to_dict("records")
    for r in recent:
        r["name"] = JOB_NAMES.get(r["job"], r["job"])
    return {"jobs": jobs, "reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])), "totals": totals,
            "freshness": freshness, "counts": counts, "recent": recent}
