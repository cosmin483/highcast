"""Settings, read from environment variables (and a .env file in the project root)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()


def _num(key: str, default: float) -> float:
    v = os.environ.get(key, "")
    return float(v) if v else default


def _list(key: str, default: str) -> list[str]:
    return [s.strip() for s in os.environ.get(key, default).split(",") if s.strip()]


@dataclass(frozen=True)
class Settings:
    database_url: str = os.environ.get("DATABASE_URL", "")

    # Public APIs (overridable so tests can point at a mock server)
    open_meteo_forecast: str = os.environ.get("OPEN_METEO_FORECAST_URL", "https://api.open-meteo.com/v1/forecast")
    open_meteo_previous: str = os.environ.get(
        "OPEN_METEO_PREVIOUS_URL", "https://previous-runs-api.open-meteo.com/v1/forecast"
    )
    iem_asos: str = os.environ.get("IEM_ASOS_URL", "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py")
    gamma_api: str = os.environ.get("GAMMA_API_URL", "https://gamma-api.polymarket.com")
    clob_api: str = os.environ.get("CLOB_API_URL", "https://clob.polymarket.com")

    # Weather models whose day-ahead forecasts become features
    weather_models: list[str] = field(
        default_factory=lambda: _list("WEATHER_MODELS", "ecmwf_ifs025,gfs_seamless,icon_seamless,gem_seamless")
    )
    history_start: str = os.environ.get("HISTORY_START", "2024-01-01")  # most archived forecasts start here
    market_backfill_days: int = int(_num("MARKET_BACKFILL_DAYS", 120))

    # Modelling
    holdout_days: int = int(_num("HOLDOUT_DAYS", 60))  # most recent days kept out of training for evaluation
    retrain_weekday: int = int(_num("RETRAIN_WEEKDAY", 6))  # 0 = Monday … 6 = Sunday
    retrain_hour_utc: int = int(_num("RETRAIN_HOUR_UTC", 3))

    # Paper trading
    stake_usd: float = _num("PAPER_STAKE_USD", 10)
    min_edge: float = _num("MIN_EDGE", 0.08)  # model probability minus price we'd pay
    min_model_prob: float = _num("MIN_MODEL_PROB", 0.15)
    start_bankroll: float = _num("START_BANKROLL", 1000)

    # Worker cadence (seconds)
    markets_every: int = int(_num("MARKETS_EVERY_SEC", 30 * 60))
    prices_every: int = int(_num("PRICES_EVERY_SEC", 10 * 60))
    observations_every: int = int(_num("OBSERVATIONS_EVERY_SEC", 60 * 60))

    # Dashboard
    dashboard_password: str = os.environ.get("DASHBOARD_PASSWORD", "")
    port: int = int(_num("PORT", 3001))

    models_dir: Path = ROOT / "models"
    reports_dir: Path = ROOT / "reports"


settings = Settings()
