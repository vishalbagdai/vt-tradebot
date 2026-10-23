"""RSI data for the dashboard's /api/rsi endpoint.

Finnhub's /indicator endpoint needs a paid plan; a free key gets 403. fetch_rsi_yahoo computes the same
RSI locally from free Yahoo daily closes and is used as the fallback.
"""

from __future__ import annotations

import time
from itertools import dropwhile

import requests
from app.services.api_usage import tracked_request


class FinnhubError(RuntimeError):
    """Raised when RSI data cannot be fetched from or parsed out of Finnhub."""


def fetch_rsi(
    token: str,
    symbol: str = "SPX",
    resolution: str = "D",
    timeperiod: int = 14,
    lookback_days: int = 365,
    *,
    session: requests.Session | None = None,
    timeout: float = 10.0,
    base_url: str = "https://finnhub.io/api/v1/indicator",
) -> dict[str, list]:
    """Fetch RSI values for a symbol from Finnhub's technical indicator endpoint.

    Args:
        token: Finnhub API key. Sent as the X-Finnhub-Token header so it stays out of URLs and logs.
        symbol: Ticker understood by Finnhub (e.g. "SPY", "^GSPC").
        resolution: Candle resolution: 1, 5, 15, 30, 60, D, W or M.
        timeperiod: RSI lookback period.
        lookback_days: How many calendar days of history to request.
        session: Optional requests.Session to reuse connections.
        timeout: Request timeout in seconds.
        base_url: Indicator endpoint (overridable for tests).

    Returns:
        {"timestamp": [unix_seconds, ...], "rsi": [...], "open": [...], "high": [...], "low": [...],
        "close": [...]} in ascending time order, all the same length. Finnhub's zero-padded warm-up
        values are removed. All lists are empty when Finnhub has no data.

    Raises:
        FinnhubError: On network failures, auth/plan/rate-limit errors, or a malformed response.
    """
    if not token:
        raise FinnhubError("Finnhub API key is missing - set the FINNHUB_API_KEY environment variable.")

    now = int(time.time())
    params = {
        "symbol": symbol,
        "resolution": resolution,
        "indicator": "rsi",
        "timeperiod": timeperiod,
        "from": now - lookback_days * 86_400,
        "to": now,
    }
    http = session or requests

    try:
        resp = tracked_request("Finnhub", "GET /indicator", http.get, base_url, params=params,
                       headers={"X-Finnhub-Token": token}, timeout=timeout)
    except requests.RequestException as exc:
        raise FinnhubError(f"Network error contacting Finnhub: {exc}") from exc

    if resp.status_code in (401, 403):
        raise FinnhubError("Finnhub rejected the request: invalid key, or your plan lacks /indicator access.")
    if resp.status_code == 429:
        raise FinnhubError("Finnhub rate limit exceeded; try again shortly.")
    if not resp.ok:
        raise FinnhubError(f"Finnhub returned HTTP {resp.status_code}: {resp.text[:200]}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise FinnhubError("Finnhub returned a non-JSON response.") from exc

    if not isinstance(payload, dict):
        raise FinnhubError("Unexpected Finnhub response shape.")
    if payload.get("error"):
        raise FinnhubError(f"Finnhub error: {payload['error']}")
    if payload.get("s") == "no_data":
        return {"timestamp": [], "rsi": [], "open": [], "high": [], "low": [], "close": []}

    keys = ("t", "rsi", "o", "h", "l", "c")
    arrays = [payload.get(k) for k in keys]
    if not all(isinstance(a, list) for a in arrays) or len({len(a) for a in arrays}) != 1:
        raise FinnhubError("Finnhub response is missing or has mismatched t/rsi/o/h/l/c arrays.")

    # Finnhub pads the first `timeperiod` points with 0 while RSI warms up; drop that prefix.
    rows = list(dropwhile(lambda r: not r[1], zip(*arrays)))
    return {
        "timestamp": [int(r[0]) for r in rows],
        "rsi": [round(float(r[1]), 2) for r in rows],
        "open": [round(float(r[2]), 4) for r in rows],
        "high": [round(float(r[3]), 4) for r in rows],
        "low": [round(float(r[4]), 4) for r in rows],
        "close": [round(float(r[5]), 4) for r in rows],
    }


def compute_rsi(closes: list[float], period: int = 14) -> list[float]:
    """Wilder's RSI for a close series. Returns len(closes) - period values (the first `period` bars warm up)."""
    if period < 1 or len(closes) <= period:
        return []
    deltas = [b - a for a, b in zip(closes, closes[1:])]
    avg_gain = sum(max(d, 0.0) for d in deltas[:period]) / period
    avg_loss = sum(max(-d, 0.0) for d in deltas[:period]) / period

    def rsi(gain: float, loss: float) -> float:
        return 100.0 if loss == 0 else 100.0 - 100.0 / (1.0 + gain / loss)

    out = [rsi(avg_gain, avg_loss)]
    for d in deltas[period:]:
        avg_gain = (avg_gain * (period - 1) + max(d, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0.0)) / period
        out.append(rsi(avg_gain, avg_loss))
    return out


# Chart timeframes: Yahoo interval to download, how much history to pull, how many days to return, and for
# 4h/12h how many hours of hourly bars make one bar. Finnhub resolution where it has one.
# fetch_days leaves several hundred bars before the visible window so the local 200 EMA fallback has
# settled; Yahoo serves hourly bars for the last 730 days only, which caps 4h/12h. Explicit dates are used
# rather than range=max, which silently returns quarterly bars for some symbols (e.g. ^SPX).
TIMEFRAMES = {
    "4h": {"interval": "1h", "fetch_days": 729, "show_days": 180, "group_hours": 4, "finnhub": None},
    "12h": {"interval": "1h", "fetch_days": 729, "show_days": 365, "group_hours": 12, "finnhub": None},
    "D": {"interval": "1d", "fetch_days": 5 * 365, "show_days": 365, "finnhub": "D"},
    "W": {"interval": "1wk", "fetch_days": 25 * 365, "show_days": 5 * 365, "finnhub": "W"},
    "M": {"interval": "1mo", "fetch_days": 60 * 365, "show_days": 20 * 365, "finnhub": "M"},
}
# Shortest real spacing between bars; Yahoo appends a live bar inside the current week/month that is closer.
_MIN_BAR_GAP = {"1wk": 6 * 86_400, "1mo": 27 * 86_400}


Bar = tuple[int, float, float, float, float]  # (timestamp, open, high, low, close)


def merge_bars(a: Bar, b: Bar) -> Bar:
    """Combine two consecutive bars into one: a's time and open, the overall high/low, b's close."""
    return (a[0], a[1], max(a[2], b[2]), min(a[3], b[3]), b[4])


def group_session_bars(bars: list[Bar], hours: int, gmtoffset: int) -> list[Bar]:
    """Merge hourly OHLC bars into `hours`-long bars, anchored to each session's first bar.

    Anchoring to the session open (not the clock) matches how charting platforms and Twelve Data build 4h
    bars for US stocks (9:30-13:30, 13:30-close) and stays correct across daylight-saving changes.
    """
    out: list[Bar] = []
    day = session_start = bucket = None
    for bar in bars:
        t = bar[0]
        local_day = (t + gmtoffset) // 86_400
        if local_day != day:
            day, session_start, bucket = local_day, t, None
        b = (t - session_start) // (hours * 3600)
        if b == bucket:
            out[-1] = merge_bars(out[-1], bar)
        else:
            out.append(bar)
            bucket = b
    return out


def compute_ema(values: list[float], period: int) -> list[float | None]:
    """EMA seeded with the SMA of the first `period` values; None until then."""
    if period < 1 or len(values) < period:
        return [None] * len(values)
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    out: list[float | None] = [None] * (period - 1) + [ema]
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
        out.append(ema)
    return out


def fetch_rsi_yahoo(
    yahoo_symbol: str,
    timeframe: str = "D",
    timeperiod: int = 14,
    ema_periods: tuple[int, ...] = (20, 50, 100, 200),
    *,
    session: requests.Session | None = None,
    timeout: float = 15.0,
) -> dict:
    """Fetch OHLC bars from Yahoo Finance for one of TIMEFRAMES and compute RSI and EMAs on the closes.

    Returns the same shape as fetch_rsi (timestamp, rsi, open, high, low, close) plus:
        "ema": {period: [...]} EMAs computed locally (None where history is too short), the fallback
            for Twelve Data;
        "timezone": the exchange's IANA time zone for labelling bars.
    Extra history beyond the returned window is downloaded so RSI and EMA have settled.

    Raises:
        ValueError: For an unknown timeframe.
        FinnhubError: On network failures or a malformed/empty Yahoo response.
    """
    tf = TIMEFRAMES.get(timeframe)
    if tf is None:
        raise ValueError(f"unknown timeframe {timeframe!r}; use one of {', '.join(TIMEFRAMES)}")
    now = int(time.time())
    params = {"interval": tf["interval"], "period1": now - tf["fetch_days"] * 86_400, "period2": now}

    http = session or requests
    try:
        resp = tracked_request(
            "Yahoo Finance", "GET /v8/finance/chart", http.get,
            f"https://query2.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(yahoo_symbol)}",
            params=params,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0 Safari/537.36"},
            timeout=timeout,
        )
        resp.raise_for_status()
        result = resp.json()["chart"]["result"][0]
        meta = result["meta"]
        q = result["indicators"]["quote"][0]
        bars: list[Bar] = []
        for t, o, h, l, c in zip(result["timestamp"], q["open"], q["high"], q["low"], q["close"]):
            if c is None:
                continue
            o = c if o is None else o
            bars.append((int(t), float(o), float(max(v for v in (h, o, c) if v is not None)),
                         float(min(v for v in (l, o, c) if v is not None)), float(c)))
    except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
        raise FinnhubError(f"Yahoo price history unavailable for {yahoo_symbol}: {exc}") from exc

    # Fold Yahoo's live duplicate of the current week/month into that period's bar.
    min_gap = _MIN_BAR_GAP.get(tf["interval"])
    if min_gap and len(bars) >= 2 and bars[-1][0] - bars[-2][0] < min_gap:
        bars[-2:] = [merge_bars(bars[-2], bars[-1])]

    if "group_hours" in tf:
        bars = group_session_bars(bars, tf["group_hours"], int(meta.get("gmtoffset") or 0))

    closes = [b[4] for b in bars]
    rsi = compute_rsi(closes, timeperiod)
    emas = {p: compute_ema(closes, p) for p in ema_periods}
    cutoff = now - tf["show_days"] * 86_400
    keep = [i for i in range(timeperiod, len(bars)) if bars[i][0] >= cutoff]
    r4 = lambda v: None if v is None else round(v, 4)
    return {
        "timestamp": [bars[i][0] for i in keep],
        "rsi": [round(rsi[i - timeperiod], 2) for i in keep],
        "open": [round(bars[i][1], 4) for i in keep],
        "high": [round(bars[i][2], 4) for i in keep],
        "low": [round(bars[i][3], 4) for i in keep],
        "close": [round(bars[i][4], 4) for i in keep],
        "ema": {p: [r4(e[i]) for i in keep] for p, e in emas.items()},
        "timezone": meta.get("exchangeTimezoneName") or "UTC",
    }
