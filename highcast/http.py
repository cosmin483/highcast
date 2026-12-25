"""One shared HTTP session with timeouts, retries and polite pacing per host."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

_session = requests.Session()
_session.headers["User-Agent"] = "highcast/1.0 (temperature forecasting research project)"
_retry = Retry(
    total=4, backoff_factor=1.5, status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=("GET", "POST"), respect_retry_after_header=True,
)
_session.mount("https://", HTTPAdapter(max_retries=_retry))
_session.mount("http://", HTTPAdapter(max_retries=_retry))

# Minimum seconds between requests to the same host (IEM asks for one request at a time).
_MIN_GAP = {"mesonet.agron.iastate.edu": 1.0}
_last: dict[str, float] = {}
_lock = threading.Lock()


def _pace(url: str) -> None:
    host = urlparse(url).hostname or ""
    gap = _MIN_GAP.get(host, 0.1)
    with _lock:
        wait = _last.get(host, 0) + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last[host] = time.monotonic()


def get_json(url: str, params: dict[str, Any] | None = None, timeout: float = 30) -> Any:
    _pace(url)
    r = _session.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return r.json()


def get_text(url: str, params: dict[str, Any] | None = None, timeout: float = 120) -> str:
    _pace(url)
    r = _session.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return r.text


def post_json(url: str, body: Any, timeout: float = 30) -> Any:
    _pace(url)
    r = _session.post(url, json=body, timeout=timeout)
    r.raise_for_status()
    return r.json()
