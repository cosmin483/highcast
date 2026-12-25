"""METAR parsing and the exact rounding rules Polymarket's temperature markets resolve with.

Rules (from the market descriptions):
- only routine METARs count (SPECI reports are excluded)
- use the T-group (tenths of °C) when present, else the whole-degree °C in the report body
- convert to °F with F = C × 9/5 + 32 and round to the nearest whole degree, halves rounding up
- observations belong to the station's local calendar day
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

_TGROUP = re.compile(r"\bT([01])(\d{3})(?:[01]\d{3})?\b")
_BODY = re.compile(r"(?:^|\s)(M?\d{2})/(M?\d{2})?(?=\s|$)")


@dataclass(frozen=True)
class Reading:
    temp_c: float
    precise: bool  # from the T-group


def parse_temperature(raw: str) -> Reading | None:
    """Temperature from a METAR, or None for specials and reports without one."""
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("SPECI"):
        return None
    m = _TGROUP.search(text)
    if m:
        value = int(m.group(2)) / 10
        return Reading(-value if m.group(1) == "1" else value, True)
    # Only look at the body, before the remarks section.
    body = text.split(" RMK", 1)[0]
    m = _BODY.search(body)
    if m:
        t = m.group(1)
        value = -float(t[1:]) if t.startswith("M") else float(t)
        return Reading(value, False)
    return None


def round_half_up(x: float) -> int:
    # The epsilon keeps values like 64.4999999 (float noise for 64.5) rounding the intended way.
    return math.floor(x + 0.5 + 1e-9)


def c_to_f(c: float) -> float:
    return c * 9 / 5 + 32


def market_reading(temp_c: float, unit: str) -> int:
    """The whole-degree value a market resolves on, in its own unit."""
    return round_half_up(c_to_f(temp_c) if unit == "F" else temp_c)
