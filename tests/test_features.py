import datetime as dt

import pandas as pd
import pytest

from highcast import features


def test_recent_bias_uses_only_days_up_to_d_minus_2():
    days = [dt.date(2026, 7, 1) + dt.timedelta(days=i) for i in range(12)]
    errors = pd.DataFrame({"icao": "KDAL", "local_date": days, "err": [1.0] * 10 + [50.0, 50.0]})
    targets = pd.DataFrame({"icao": ["KDAL", "KDAL"], "local_date": [days[11], days[11] + dt.timedelta(days=1)]})
    bias = features._recent_bias(errors, targets)
    # Day 12 (index 11) may use errors up to day 10 (index 9): all 1.0, none of the 50s.
    assert bias.iloc[0] == pytest.approx(1.0)
    # The next day may use day 11 (index 10), so one 50 enters the 8-day window.
    assert bias.iloc[1] == pytest.approx((7 * 1.0 + 50.0) / 8)


def test_missing_history_gives_zero_bias():
    targets = pd.DataFrame({"icao": ["EGLC"], "local_date": [dt.date(2026, 7, 1)]})
    empty = pd.DataFrame(columns=["icao", "local_date", "err"])
    assert features._recent_bias(empty, targets).iloc[0] == 0.0
