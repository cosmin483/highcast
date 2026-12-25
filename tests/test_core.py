import datetime as dt
import math

import numpy as np
import pandas as pd
import pytest

from highcast.markets import Bucket, bucket_probabilities, detect_unit, parse_bucket, parse_station, parse_title
from highcast.metar import market_reading, parse_temperature, round_half_up
from highcast.models import crps_normal
from highcast import validate


# ---- METAR parsing and the market's rounding rules ---------------------------------------

def test_tgroup_is_preferred_over_body():
    r = parse_temperature("KDAL 171853Z 18010KT 10SM CLR 18/09 A3001 RMK AO2 SLP160 T01830094")
    assert r.temp_c == pytest.approx(18.3) and r.precise


def test_negative_tgroup():
    assert parse_temperature("KORD 171851Z 27012KT 10SM BKN030 M02/M08 A3012 RMK AO2 T10221078").temp_c == pytest.approx(-2.2)


@pytest.mark.parametrize("raw,expected", [
    ("EGLC 171850Z 24010KT 9999 FEW030 12/05 Q1015", 12.0),
    ("EGLC 171850Z 24010KT 9999 FEW030 07/05 Q1015", 7.0),
    ("EGLC 171850Z 24010KT 9999 FEW030 M03/M05 Q1015", -3.0),
    ("EGLC 171850Z 24010KT 9999 FEW030 M00/M01 Q1015", 0.0),
    ("EGLC 171850Z 24010KT 9999 FEW030 15/ Q1015", 15.0),
])
def test_body_temperature(raw, expected):
    r = parse_temperature(raw)
    assert r.temp_c == pytest.approx(expected) and not r.precise


def test_specials_and_missing_are_ignored():
    assert parse_temperature("SPECI KDAL 171912Z 18010KT 10SM CLR 19/09 A3001") is None
    assert parse_temperature("KDAL 171853Z AUTO 18010KT 10SM CLR A3001") is None


def test_remarks_numbers_are_not_mistaken_for_temperature():
    # Body has no temperature; "33/10" in the remarks must not be used.
    assert parse_temperature("KXYZ 171853Z 18010KT 10SM CLR A3001 RMK 33/10") is None


def test_rounding_examples_from_market_rules():
    assert market_reading(18.3, "F") == 65  # 64.94 °F
    assert market_reading(17.8, "F") == 64  # 64.04 °F
    assert round_half_up(64.5) == 65 and round_half_up(-0.5) == 0
    assert market_reading(12.5, "C") == 13


# ---- market parsing -------------------------------------------------------------------------

def test_title_parsing():
    assert parse_title("Highest temperature in Dallas on December 17?", 2026) == ("Dallas", dt.date(2026, 12, 17))
    assert parse_title("Highest temperature in New York City on Jan 3, 2027?", 2026) == ("New York City", dt.date(2027, 1, 3))
    assert parse_title("Will it rain in London?", 2026) is None


def test_station_from_description():
    assert parse_station("… reported at Dallas Love Field (KDAL) on 17 Dec '26.") == "KDAL"


@pytest.mark.parametrize("label,bucket", [
    ("47°F or below", Bucket(None, 47)), ("48-49°F", Bucket(48, 49)), ("66°F or higher", Bucket(66, None)),
    ("90° to 91°", Bucket(90, 91)), ("25°C", Bucket(25, 25)), ("-2°C", Bucket(-2, -2)),
    ("13°C or higher", Bucket(13, None)), ("4°C or below", Bucket(None, 4)), ("-3--2°C", Bucket(-3, -2)),
])
def test_bucket_labels(label, bucket):
    assert parse_bucket(label) == bucket


def test_unit_detection():
    assert detect_unit(["48-49°F", "50-51°F"]) == "F"
    assert detect_unit(["12°C", "13°C or higher"]) == "C"


def test_bucket_coverage_check():
    good = [parse_bucket(x) for x in ["47°F or below", "48-49°F", "50-51°F", "52°F or higher"]]
    gap = [parse_bucket(x) for x in ["47°F or below", "48-49°F", "52°F or higher"]]
    assert validate.buckets_cover_everything(good)
    assert not validate.buckets_cover_everything(gap)


# ---- probabilities ---------------------------------------------------------------------------

def test_bucket_probabilities_sum_to_one_and_peak_at_mean():
    bs = [Bucket(None, 47)] + [Bucket(k, k + 1) for k in range(48, 66, 2)] + [Bucket(66, None)]
    ps = bucket_probabilities(56.0, 2.0, bs)
    assert sum(ps) == pytest.approx(1)
    assert bs[int(np.argmax(ps))].contains(56)


def test_rounding_boundary_is_respected():
    # An unrounded 64.6 °F is read as 65, so "65°F or higher" should get most of the probability.
    ps = bucket_probabilities(64.9, 0.3, [Bucket(None, 64), Bucket(65, None)])
    assert ps[1] > 0.8


def test_crps_matches_numeric_integration():
    y, mu, s = 1.3, 0.2, 1.1
    xs = np.linspace(-15, 15, 200001)
    cdf = 0.5 * (1 + np.vectorize(math.erf)((xs - mu) / (s * math.sqrt(2))))
    numeric = np.trapezoid((cdf - (xs >= y)) ** 2, xs)
    assert crps_normal(np.array([y]), np.array([mu]), np.array([s]))[0] == pytest.approx(numeric, rel=1e-3)


# ---- validation ---------------------------------------------------------------------------------

def _obs(temps, start="2026-07-01 00:53", icao="KDAL"):
    times = pd.date_range(start, periods=len(temps), freq="h", tz="UTC")
    return pd.DataFrame({"icao": icao, "obs_time": times, "temp_c": temps, "precise": True, "raw": ""})


def test_spike_and_range_rejection():
    df = _obs([20.0, 21.0, 45.0, 22.0, 23.0, 99.0, 24.0])
    clean, rejected = validate.observations(df)
    assert rejected["isolated spike"] == 1
    assert rejected["outside -60..60 °C"] == 1
    assert 45.0 not in clean["temp_c"].values


def test_duplicates_keep_precise_reading():
    df = pd.concat([_obs([20.0]), _obs([20.3])])
    df["precise"] = [False, True]
    clean, rejected = validate.observations(df)
    assert len(clean) == 1 and clean["temp_c"].iloc[0] == pytest.approx(20.3)
    assert rejected["duplicate timestamp"] == 1


def test_daily_high_uses_local_day():
    # 04:53 UTC on Jul 2 is 23:53 on Jul 1 in Dallas (CDT, UTC-5).
    obs = _obs([30.0] * 24, start="2026-07-01 05:53")
    obs.loc[23, "temp_c"] = 35.0  # 2026-07-02 04:53 UTC
    highs = validate.daily_highs(obs, "America/Chicago").set_index("local_date")
    assert highs.loc[dt.date(2026, 7, 1), "high_c"] == 35.0
    assert bool(highs.loc[dt.date(2026, 7, 1), "complete"])


def test_short_day_is_incomplete():
    highs = validate.daily_highs(_obs([20.0] * 10, start="2026-07-01 12:53"), "UTC")
    assert not highs["complete"].any()
