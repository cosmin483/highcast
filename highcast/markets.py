"""Understanding Polymarket's daily-temperature events: titles, stations and bucket labels."""
from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass

TITLE = re.compile(
    r"^Highest temperature in (?P<city>.+?) on (?P<month>[A-Za-z]+)\.? (?P<day>\d{1,2})(?:,? (?P<year>\d{4}))?\s*\?$",
    re.IGNORECASE,
)
STATION = re.compile(r"\(([A-Z]{4})\)")
_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], start=1)}
_MONTHS.update({k[:3]: v for k, v in list(_MONTHS.items())})
_MONTHS["sept"] = 9

_NUM = r"(-?\d+)\s*°?\s*([FC])?"


@dataclass(frozen=True)
class Bucket:
    lo: int | None  # inclusive; None = no lower bound
    hi: int | None  # inclusive; None = no upper bound

    def contains(self, value: int) -> bool:
        return (self.lo is None or value >= self.lo) and (self.hi is None or value <= self.hi)


def parse_title(title: str, fallback_year: int) -> tuple[str, dt.date] | None:
    m = TITLE.match(title.strip())
    if not m:
        return None
    month = _MONTHS.get(m.group("month").lower())
    if not month:
        return None
    year = int(m.group("year") or fallback_year)
    try:
        return m.group("city").strip(), dt.date(year, month, int(m.group("day")))
    except ValueError:
        return None


def parse_station(description: str) -> str | None:
    m = STATION.search(description or "")
    return m.group(1) if m else None


def parse_bucket(label: str) -> Bucket | None:
    s = label.strip().replace("–", "-").replace("—", "-").replace("≤", "").replace("≥", "")
    s = re.sub(r"\s+", " ", s)
    m = re.fullmatch(_NUM + r"\s*(?:or )?(?:below|lower|less|under)", s, re.I)
    if m:
        return Bucket(None, int(m.group(1)))
    m = re.fullmatch(_NUM + r"\s*(?:or )?(?:higher|above|more|over)", s, re.I)
    if m:
        return Bucket(int(m.group(1)), None)
    m = re.fullmatch(_NUM + r"\s*(?:-|to)\s*" + _NUM, s, re.I)
    if m:
        lo, hi = int(m.group(1)), int(m.group(3))
        return Bucket(min(lo, hi), max(lo, hi))
    m = re.fullmatch(_NUM, s, re.I)
    if m:
        v = int(m.group(1))
        return Bucket(v, v)
    return None


def detect_unit(labels: list[str], description: str = "") -> str:
    text = " ".join(labels) + " " + (description or "")
    return "C" if "°C" in text or re.search(r"\d\s*C\b", " ".join(labels)) else "F"


# ---- probabilities --------------------------------------------------------------

def _phi(z: float) -> float:
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def bucket_probabilities(mu: float, sigma: float, buckets: list[Bucket]) -> list[float]:
    """P(each bucket) when the true reading, before rounding, is Normal(mu, sigma) in the market unit.

    A reading of k means the unrounded value fell in [k - 0.5, k + 0.5).
    """
    sigma = max(sigma, 0.3)
    out = []
    for b in buckets:
        upper = 1.0 if b.hi is None else _phi((b.hi + 0.5 - mu) / sigma)
        lower = 0.0 if b.lo is None else _phi((b.lo - 0.5 - mu) / sigma)
        out.append(max(0.0, upper - lower))
    total = sum(out)
    # Buckets should cover every value; renormalise in case the market's set has gaps.
    return [p / total for p in out] if total > 0 else [1 / len(out)] * len(out)
