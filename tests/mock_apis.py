"""A fake Open-Meteo, IEM, Polymarket Gamma and Polymarket CLOB, all driven by one synthetic
"true" weather history, so the whole pipeline can run offline.

    python tests/mock_apis.py 4020
Then point the *_URL settings at http://localhost:4020/<service>/...
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import random
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

STATIONS = {
    "KDAL": {"city": "Dallas", "lat": 32.847, "lon": -96.852, "tz": "America/Chicago", "unit": "F", "base": 24.0,
             "amp": 10.0, "name": "Dallas Love Field"},
    "KORD": {"city": "Chicago", "lat": 41.979, "lon": -87.904, "tz": "America/Chicago", "unit": "F", "base": 15.0,
             "amp": 14.0, "name": "Chicago O'Hare Intl Airport"},
    "EGLC": {"city": "London", "lat": 51.505, "lon": 0.055, "tz": "Europe/London", "unit": "C", "base": 14.5,
             "amp": 7.0, "name": "London City Airport"},
}
MODELS = {"ecmwf_ifs025": (0.2, 1.3), "gfs_seamless": (-0.9, 1.9), "icon_seamless": (0.6, 1.6),
          "gem_seamless": (-0.3, 2.2)}  # (bias, noise) in °C
TODAY = dt.date.today()
FIRST = TODAY - dt.timedelta(days=400)


def rng(*key) -> random.Random:
    return random.Random(int(hashlib.md5("|".join(map(str, key)).encode()).hexdigest()[:12], 16))


def true_high(icao: str, day: dt.date) -> float:
    s = STATIONS[icao]
    doy = day.timetuple().tm_yday
    seasonal = s["base"] + s["amp"] * math.sin(2 * math.pi * (doy - 110) / 365.25)
    # Slowly varying weather anomaly (sum of a few random waves) plus day-to-day noise.
    r = rng(icao, "waves")
    anomaly = sum(r.uniform(1, 3) * math.sin(2 * math.pi * day.toordinal() / r.uniform(4, 15) + r.uniform(0, 6))
                  for _ in range(3))
    return round(seasonal + anomaly + rng(icao, day).gauss(0, 1.2), 1)


def hourly_curve(high: float, hour: float) -> float:
    low = high - 9
    return low + (high - low) * (0.5 + 0.5 * math.cos(2 * math.pi * (hour - 15) / 24))


def forecast_high(icao: str, day: dt.date, model: str, live: bool = False) -> float:
    bias, noise = MODELS[model]
    station_bias = rng(icao, model, "bias").gauss(0, 0.8)
    return true_high(icao, day) + bias + station_bias + rng(icao, day, model, live).gauss(0, noise * (0.9 if live else 1))


def crowd_mean(icao: str, day: dt.date) -> float:
    return true_high(icao, day) + rng(icao, day, "crowd").gauss(0, 1.5)


def to_unit(c: float, unit: str) -> float:
    return c * 9 / 5 + 32 if unit == "F" else c


def reading(icao: str, day: dt.date) -> int:
    s = STATIONS[icao]
    return math.floor(to_unit(true_high(icao, day), s["unit"]) + 0.5 + 1e-9)


# ---- markets -------------------------------------------------------------------------

def buckets(icao: str, day: dt.date) -> list[tuple[str, int | None, int | None]]:
    unit = STATIONS[icao]["unit"]
    c = round(to_unit(crowd_mean(icao, day) + rng(icao, day, "anchor").gauss(0, 1), unit))
    if unit == "F":
        start = c - 9 + (c % 2)  # even/odd alignment like the real ranges
        out = [(f"{start - 1}°F or below", None, start - 1)]
        for k in range(start, start + 20, 2):
            out.append((f"{k}-{k + 1}°F", k, k + 1))
        out.append((f"{start + 20}°F or higher", start + 20, None))
    else:
        out = [(f"{c - 5}°C or below", None, c - 5)]
        out += [(f"{k}°C", k, k) for k in range(c - 4, c + 5)]
        out.append((f"{c + 5}°C or higher", c + 5, None))
    return out


def phi(z: float) -> float:
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def crowd_probs(icao: str, day: dt.date, hours_before: float = 12) -> list[float]:
    unit = STATIONS[icao]["unit"]
    mu = to_unit(crowd_mean(icao, day), unit)
    sigma = (2.0 if unit == "F" else 1.1) * (0.6 + hours_before / 60)
    ps = []
    for _, lo, hi in buckets(icao, day):
        up = 1 if hi is None else phi((hi + 0.5 - mu) / sigma)
        dn = 0 if lo is None else phi((lo - 0.5 - mu) / sigma)
        ps.append(max(0.002, up - dn))
    t = sum(ps)
    return [p / t for p in ps]


def event(icao: str, day: dt.date) -> dict:
    s = STATIONS[icao]
    closed = day < TODAY
    r = reading(icao, day)
    probs = crowd_probs(icao, day)
    markets = []
    for i, (label, lo, hi) in enumerate(buckets(icao, day)):
        won = (lo is None or r >= lo) and (hi is None or r <= hi)
        markets.append({
            "id": f"m-{icao}-{day}-{i}", "groupItemTitle": label,
            "question": f"Will the highest temperature in {s['city']} be {label} on {day:%B} {day.day}?",
            "clobTokenIds": json.dumps([f"tok-{icao}-{day}-{i}", f"tok-{icao}-{day}-{i}-no"]),
            "outcomePrices": json.dumps(["1", "0"] if closed and won else ["0", "1"] if closed else
                                        [f"{probs[i]:.3f}", f"{1 - probs[i]:.3f}"]),
            "closed": closed,
            "description": f"This market will resolve to the temperature range that contains the highest temperature "
                           f"reported at {s['name']} ({icao}) on {day:%d %b '%y}.",
        })
    return {
        "id": f"ev-{icao}-{day}", "slug": f"highest-temperature-in-{s['city'].lower()}-on-{day:%B-%d-%Y}".lower(),
        "title": f"Highest temperature in {s['city']} on {day:%B} {day.day}?", "closed": closed,
        "endDate": f"{day}T12:00:00Z", "description": markets[0]["description"], "markets": markets,
    }


def all_events(closed: bool) -> list[dict]:
    days = [TODAY - dt.timedelta(days=k) for k in range(1, 150)] if closed else [TODAY + dt.timedelta(days=k) for k in (0, 1, 2)]
    return [event(i, d) for d in days for i in STATIONS]


def token_info(token: str):
    _, icao, y, m, d, i = token.split("-")[:6]
    return icao, dt.date(int(y), int(m), int(d)), int(i)


# ---- HTTP ---------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ctype="application/json", code=200):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        u = urlparse(self.path)
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or "[]")
        if u.path == "/clob/books":
            out = []
            for item in body:
                icao, day, i = token_info(item["token_id"])
                p = crowd_probs(icao, day, hours_before=24)[i]
                out.append({"asset_id": item["token_id"],
                            "bids": [{"price": f"{max(0.001, p - 0.01):.3f}", "size": "200"}],
                            "asks": [{"price": f"{min(0.999, p + 0.01):.3f}", "size": "200"}]})
            return self._send(out)
        self._send({"error": "not found"}, code=404)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        path = u.path

        if path in ("/openmeteo/v1/forecast", "/previous/v1/forecast"):
            lat, lon = float(q["latitude"]), float(q["longitude"])
            icao = min(STATIONS, key=lambda k: abs(STATIONS[k]["lat"] - lat) + abs(STATIONS[k]["lon"] - lon))
            s = STATIONS[icao]
            if q.get("timezone") == "auto":
                return self._send({"timezone": s["tz"], "hourly": {"time": [], "temperature_2m": []}})
            if path.startswith("/previous"):
                start, end = dt.date.fromisoformat(q["start_date"]), dt.date.fromisoformat(q["end_date"])
                var, live = "temperature_2m_previous_day1", False
            else:
                start, end = TODAY, TODAY + dt.timedelta(days=int(q.get("forecast_days", 3)) - 1)
                var, live = "temperature_2m", True
            models = q["models"].split(",")
            times, cols = [], {f"{var}_{m}": [] for m in models}
            d = start
            while d <= end:
                for h in range(24):
                    times.append(f"{d}T{h:02d}:00")
                    for m in models:
                        cols[f"{var}_{m}"].append(round(hourly_curve(forecast_high(icao, d, m, live), h), 1)
                                                  if d >= FIRST else None)
                d += dt.timedelta(days=1)
            return self._send({"timezone": s["tz"], "hourly": {"time": times, **cols}})

        if path == "/iem/asos.py":
            sid = q["station"]
            icao = next((k for k in STATIONS if k == sid or k[1:] == sid), None)
            # Like the real service: contiguous-US stations only answer to the 3-letter id.
            if icao is None or (icao.startswith("K") and sid == icao):
                return self._send("station,valid,lon,lat,metar\n", "text/csv")
            s = STATIONS[icao]
            start = dt.date(int(q["year1"]), int(q["month1"]), int(q["day1"]))
            end = dt.date(int(q["year2"]), int(q["month2"]), int(q["day2"]))
            tz = ZoneInfo(s["tz"])
            lines = ["station,valid,lon,lat,metar"]
            d = start - dt.timedelta(days=1)
            while d <= end:
                if d >= FIRST:
                    high = true_high(icao, d)
                    for h in range(24):
                        local = dt.datetime(d.year, d.month, d.day, h, 53, tzinfo=tz)
                        utc = local.astimezone(dt.timezone.utc)
                        if not (dt.datetime(start.year, start.month, start.day, tzinfo=dt.timezone.utc) <= utc <
                                dt.datetime(end.year, end.month, end.day, tzinfo=dt.timezone.utc)):
                            continue
                        if utc > dt.datetime.now(dt.timezone.utc):
                            continue
                        # The day's high happens at the 15:53 report; others follow the diurnal curve.
                        t = high if h == 15 else min(high - 0.3, round(hourly_curve(high, h + 53 / 60), 1))
                        body_t = f"{'M' if t < 0 else ''}{abs(round(t)):02d}"
                        if s["unit"] == "F":
                            tg = f"T{1 if t < 0 else 0}{abs(round(t * 10)):03d}0050"
                            metar = f"{icao} {utc:%d%H%M}Z 18008KT 10SM CLR {body_t}/05 A3001 RMK AO2 {tg}"
                        else:
                            metar = f"{icao} {utc:%d%H%M}Z 24010KT 9999 FEW030 {body_t}/05 Q1015"
                        lines.append(f"{sid},{utc:%Y-%m-%d %H:%M},{s['lon']},{s['lat']},{metar}")
                d += dt.timedelta(days=1)
            return self._send("\n".join(lines) + "\n", "text/csv")

        if path == "/gamma/events":
            if q.get("tag_slug") != "daily-temperature":
                return self._send([])
            events = all_events(q.get("closed") == "true")
            off, lim = int(q.get("offset", 0)), int(q.get("limit", 100))
            return self._send(events[off:off + lim])

        if path == "/clob/prices-history":
            icao, day, i = token_info(q["market"])
            start, end = int(q["startTs"]), int(q["endTs"])
            day_start = dt.datetime(day.year, day.month, day.day, tzinfo=ZoneInfo(STATIONS[icao]["tz"])).timestamp()
            hist = []
            for t in range(start - start % 3600, end, 3600):
                hours_before = (day_start - t) / 3600
                if hours_before < 0:
                    continue
                hist.append({"t": t, "p": round(crowd_probs(icao, day, min(60, hours_before))[i], 4)})
            return self._send({"history": hist})

        self._send({"error": "not found"}, code=404)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 4020
    print(f"mock APIs on :{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
