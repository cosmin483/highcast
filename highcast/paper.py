"""Live predictions for upcoming markets, and paper bets where the model disagrees with the market.

No real money is involved: a paper bet records the price we could have paid and settles when the
market resolves.
"""
from __future__ import annotations

import json
import logging

import numpy as np
import pandas as pd

from . import db, features, models
from .config import settings
from .markets import Bucket, bucket_probabilities
from .metar import c_to_f

log = logging.getLogger(__name__)

PRICE_MAX_AGE = pd.Timedelta(minutes=40)


def _latest_prices(tokens: list[str]) -> pd.DataFrame:
    if not tokens:
        return pd.DataFrame(columns=["token_id", "ts", "price", "ask"])
    return db.read("""
        SELECT DISTINCT ON (token_id) token_id, ts, price, ask FROM prices
        WHERE token_id = ANY(:t) AND source IN ('book', 'gamma') ORDER BY token_id, ts DESC""", {"t": tokens})


def predict_and_bet() -> None:
    bundle = models.champion()
    if bundle is None:
        log.info("no trained model yet; skipping predictions")
        return
    with db.pipeline_run("predict") as run:
        events = db.read("""
            SELECT e.event_id, e.icao, e.target_date, e.unit, s.timezone FROM events e JOIN stations s USING (icao)
            WHERE NOT e.closed AND e.target_date >= CURRENT_DATE - 1""")
        if events.empty:
            return
        now = pd.Timestamp.now(tz="UTC")
        # Only predict days that haven't started yet at the station: once a day is under way the
        # market sees the morning's temperatures and the model doesn't.
        events["day_start"] = [pd.Timestamp(d).tz_localize(tz) for d, tz in zip(events["target_date"], events["timezone"])]
        events = events[events["day_start"] > now].reset_index(drop=True)
        run["rows_in"] = len(events)
        if events.empty:
            return
        rows = features.live_rows(events.rename(columns={"target_date": "local_date"}))
        mu, sigma = models.predict(bundle, rows)
        buckets = db.read("SELECT * FROM buckets WHERE event_id = ANY(:e) ORDER BY event_id, position",
                          {"e": events["event_id"].tolist()})
        prices = _latest_prices(buckets["token_id"].tolist())
        prices["ts"] = pd.to_datetime(prices["ts"], utc=True)
        pmap = {r.token_id: r for r in prices.itertuples()}
        open_bets = set(db.read("SELECT event_id FROM paper_bets")["event_id"])

        for i, ev in events.iterrows():
            if np.isnan(mu[i]):
                continue
            bk = buckets[buckets["event_id"] == ev.event_id]
            if bk.empty:
                continue
            m_u = c_to_f(mu[i]) if ev.unit == "F" else mu[i]
            s_u = sigma[i] * 9 / 5 if ev.unit == "F" else sigma[i]
            bl = [Bucket(None if pd.isna(b.lo) else int(b.lo), None if pd.isna(b.hi) else int(b.hi))
                  for b in bk.itertuples()]
            probs = bucket_probabilities(m_u, s_u, bl)
            market = {}
            for b in bk.itertuples():
                q = pmap.get(b.token_id)
                if q is not None and q.price is not None and now - q.ts <= PRICE_MAX_AGE * 6:
                    market[b.token_id] = float(q.price)
            total = sum(market.values())
            market_norm = {k: v / total for k, v in market.items()} if total > 0 else None
            db.upsert("predictions", [{
                "event_id": ev.event_id, "model_version": bundle.version, "made_at": now,
                "mu_c": float(mu[i]), "sigma_c": float(sigma[i]),
                "probs": json.dumps(dict(zip(bk["token_id"], probs))),
                "market_probs": json.dumps(market_norm) if market_norm else None,
            }], ["event_id", "model_version"], update=["made_at", "mu_c", "sigma_c", "probs", "market_probs"])
            run["rows_out"] += 1

            # Paper bet: at most one per event, only within 36 hours of the day starting, only on a fresh ask.
            if ev.event_id in open_bets or ev.day_start - now > pd.Timedelta(hours=36):
                continue
            best = None
            for b, p in zip(bk.itertuples(), probs):
                q = pmap.get(b.token_id)
                if q is None or q.ask is None or pd.isna(q.ask) or now - q.ts > PRICE_MAX_AGE:
                    continue
                edge = p - float(q.ask)
                if p >= settings.min_model_prob and edge >= settings.min_edge and q.ask < 0.97:
                    if best is None or edge > best[2]:
                        best = (b, p, edge, float(q.ask))
            if best:
                b, p, edge, ask = best
                db.upsert("paper_bets", [{
                    "event_id": ev.event_id, "token_id": b.token_id, "label": b.label,
                    "model_version": bundle.version, "p_model": float(p), "price": ask,
                    "stake": settings.stake_usd, "placed_at": now, "status": "open",
                }], ["event_id"])
                log.info("paper bet: %s %s at %.2f (model %.2f)", ev.event_id, b.label, ask, p)


def settle() -> None:
    with db.pipeline_run("settle") as run:
        bets = db.read("""
            SELECT pb.id, pb.stake, pb.price, b.won, e.closed FROM paper_bets pb
            JOIN buckets b ON b.token_id = pb.token_id JOIN events e ON e.event_id = pb.event_id
            WHERE pb.status = 'open' AND e.closed AND b.won IS NOT NULL""")
        run["rows_in"] = len(bets)
        for r in bets.itertuples():
            pnl = r.stake / r.price - r.stake if r.won else -r.stake
            db.execute("UPDATE paper_bets SET status = :s, pnl = :p, settled_at = now() WHERE id = :id",
                       {"s": "won" if r.won else "lost", "p": float(pnl), "id": int(r.id)})
            run["rows_out"] += 1
