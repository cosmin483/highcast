"""Polymarket public APIs: daily-temperature events (Gamma), order books and price history (CLOB)."""
from __future__ import annotations

import json
import logging
from typing import Any

from ..config import settings
from ..http import get_json, post_json
from ..markets import TITLE

log = logging.getLogger(__name__)

TAG_SLUGS = ["daily-temperature", "highest-temperature", "high-temperature", "temperature", "weather"]


def _as_list(v: Any) -> list:
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        try:
            p = json.loads(v)
            return p if isinstance(p, list) else []
        except ValueError:
            return []
    return []


def temperature_events(closed: bool, max_events: int = 500) -> list[dict]:
    """'Highest temperature in … on …?' events, newest first."""
    for slug in TAG_SLUGS:
        found: list[dict] = []
        offset = 0
        while len(found) < max_events:
            page = get_json(f"{settings.gamma_api}/events", {
                "tag_slug": slug, "closed": str(closed).lower(), "limit": 100, "offset": offset,
                "order": "endDate", "ascending": "false",
            })
            items = page if isinstance(page, list) else page.get("data", []) if isinstance(page, dict) else []
            if not items:
                break
            found += [e for e in items if TITLE.match((e.get("title") or "").strip())]
            offset += len(items)
            if len(items) < 100:
                break
        if found:
            return found[:max_events]
    return []


def event_buckets(event: dict) -> list[dict]:
    """One entry per bucket: label, YES token id, current price and (if settled) whether it won."""
    out = []
    for m in event.get("markets") or []:
        tokens = _as_list(m.get("clobTokenIds"))
        prices = [float(p) for p in _as_list(m.get("outcomePrices")) if p not in (None, "")]
        if not tokens:
            continue
        won = None
        if m.get("closed") and prices:
            won = prices[0] >= 0.99 if max(prices) >= 0.99 else None
        out.append({
            "label": (m.get("groupItemTitle") or m.get("question") or "").strip(),
            "token_id": str(tokens[0]),
            "price": prices[0] if prices else None,
            "won": won,
        })
    return out


def books(token_ids: list[str]) -> dict[str, dict]:
    """Best bid and ask per token."""
    out: dict[str, dict] = {}
    for i in range(0, len(token_ids), 200):
        chunk = token_ids[i:i + 200]
        res = post_json(f"{settings.clob_api}/books", [{"token_id": t} for t in chunk])
        for b in res if isinstance(res, list) else []:
            bids = [float(x["price"]) for x in b.get("bids") or [] if float(x.get("size", 0)) > 0]
            asks = [float(x["price"]) for x in b.get("asks") or [] if float(x.get("size", 0)) > 0]
            out[str(b.get("asset_id"))] = {"bid": max(bids) if bids else None, "ask": min(asks) if asks else None}
    return out


def price_history(token_id: str, start_ts: int, end_ts: int) -> list[tuple[int, float]]:
    res = get_json(f"{settings.clob_api}/prices-history", {
        "market": token_id, "startTs": start_ts, "endTs": end_ts, "fidelity": 60,
    })
    return [(int(p["t"]), float(p["p"])) for p in (res or {}).get("history", [])]
