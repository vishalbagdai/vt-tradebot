"""EMAs (20/50/100/200) from Twelve Data, aligned to the dashboard's price bars.

Twelve Data returns indicator values keyed by exchange-local datetime strings ("2026-09-24" for daily bars,
"2026-09-24 13:30:00" for 4h bars). Its 4h bars start at 9:30 and 13:30 New York time, the same session
anchoring finnhub_rsi.group_session_bars uses, so values can be matched to Yahoo bars by that key.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from app.services.api_usage import tracked_request

# Dashboard timeframe -> Twelve Data interval. Twelve Data has no 12h interval.
TD_INTERVALS = {"4h": "4h", "D": "1day", "W": "1week", "M": "1month"}

# Successful responses are reused for a while: each EMA costs one API credit and the free plan allows
# 8 per minute, so re-rendering or flipping back to a timeframe shouldn't spend more.
CACHE_TTL = 600
_cache: dict[tuple, tuple[float, dict[str, float]]] = {}
_cache_lock = threading.Lock()


class TwelveDataError(RuntimeError):
    """Raised when an EMA series cannot be fetched from Twelve Data or matched to the price bars."""


def fetch_ema(
    token: str,
    symbol: str,
    interval: str,
    time_period: int = 200,
    outputsize: int = 1000,
    *,
    session: requests.Session | None = None,
    timeout: float = 15.0,
    base_url: str = "https://api.twelvedata.com/ema",
) -> dict[str, float]:
    """Fetch an EMA series from Twelve Data.

    Args:
        token: Twelve Data API key (sent as the Authorization header, not in the URL).
        symbol: Twelve Data symbol, e.g. "QQQ" or "SPX".
        interval: Twelve Data interval, e.g. "4h", "1day", "1week", "1month".
        time_period: EMA length.
        outputsize: Number of most recent values to return (Twelve Data max 5000).
        session: Optional requests.Session to reuse connections.
        timeout: Request timeout in seconds.
        base_url: EMA endpoint (overridable for tests).

    Returns:
        {exchange-local datetime string: ema value}.

    Raises:
        TwelveDataError: On a missing key, network failure, API error (auth, plan, rate limit, unknown
            symbol) or malformed response.
    """
    if not token:
        raise TwelveDataError("TWELVEDATA_API_KEY environment variable is not set")
    params = {"symbol": symbol, "interval": interval, "time_period": time_period, "outputsize": outputsize}
    key = (token, *params.values())
    with _cache_lock:
        hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_TTL:
        return hit[1]
    http = session or requests
    try:
        resp = tracked_request("Twelve Data", "GET /ema", http.get, base_url, params=params,
                       headers={"Authorization": f"apikey {token}"}, timeout=timeout)
        payload = resp.json()
    except requests.RequestException as exc:
        raise TwelveDataError(f"network error contacting Twelve Data: {exc}") from exc
    except ValueError as exc:
        raise TwelveDataError(f"Twelve Data returned a non-JSON response (HTTP {resp.status_code})") from exc

    # Twelve Data reports most errors as HTTP 200 with {"status": "error", "code": ..., "message": ...}.
    if not isinstance(payload, dict) or payload.get("status") == "error" or not resp.ok:
        msg = payload.get("message") if isinstance(payload, dict) else None
        code = payload.get("code", resp.status_code) if isinstance(payload, dict) else resp.status_code
        raise TwelveDataError(f"Twelve Data error {code}: {msg or resp.text[:200]}")

    try:
        values = {v["datetime"]: float(v["ema"]) for v in payload["values"]}
    except (KeyError, TypeError, ValueError) as exc:
        raise TwelveDataError("unexpected Twelve Data EMA response shape") from exc
    with _cache_lock:
        _cache[key] = (time.monotonic(), values)
    return values


def ema_for_bars(
    token: str,
    symbol: str,
    timeframe: str,
    timestamps: list[int],
    closes: list[float],
    tz_name: str,
    time_period: int = 200,
) -> list[float | None]:
    """Twelve Data EMA values aligned one-to-one with the given bars (None where Twelve Data has no value).

    Raises:
        TwelveDataError: If the timeframe isn't offered, the request fails, or the values don't line up
            with the bars (too few matches, or a price scale that doesn't match the closes).
    """
    interval = TD_INTERVALS.get(timeframe)
    if interval is None:
        raise TwelveDataError(f"Twelve Data has no {timeframe} interval")
    if not timestamps:
        return []
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise TwelveDataError(f"unknown time zone {tz_name!r} (pip install tzdata)") from exc

    by_dt = fetch_ema(token, symbol, interval, time_period, outputsize=min(5000, len(timestamps) + 50))
    key_fmt = "%Y-%m-%d %H:%M:%S" if interval == "4h" else "%Y-%m-%d"
    ema = [by_dt.get(datetime.fromtimestamp(t, tz).strftime(key_fmt)) for t in timestamps]

    matched = [(e, c) for e, c in zip(ema, closes) if e is not None]
    if len(matched) < len(timestamps) // 2:
        raise TwelveDataError(f"only {len(matched)} of {len(timestamps)} Twelve Data values matched the price bars")
    # Guard against Twelve Data resolving the symbol to a different instrument on another price scale
    # (e.g. SPX instead of XSP, 10x). The band is wide because a 200-month EMA can sit far below price.
    # Only the latest value is checked, since shorter EMAs have no leading gap.
    e, c = matched[-1]
    if not 0.2 < e / c < 5:
        raise TwelveDataError(f"Twelve Data {symbol} EMA ({e:,.2f}) doesn't match the price scale ({c:,.2f})")
    return [None if v is None else round(v, 4) for v in ema]
