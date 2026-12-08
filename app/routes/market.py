"""Market data and status endpoints used by the Options dashboard and API usage pages (no trade token needed)."""

import traceback

from flask import Blueprint, request

import config
from app.models import tradebot_db
from app.routes.common import json_response
from app.runtime import control
from app.services.finnhub_rsi import TIMEFRAMES, FinnhubError, fetch_rsi, fetch_rsi_yahoo
from app.services.notify_slack import send_slack
from app.services.spx_options_data import INDICES, VOL_INDEX_FOR, VOL_INDICES, collect_report, resolve_symbol
from app.services.twelvedata_ema import TwelveDataError, ema_for_bars

bp = Blueprint("market", __name__)

EMA_PERIODS = (20, 50, 100, 200)


def _arg(key, default):
    """Query parameter, with blank values treated as absent."""
    return request.args.get(key) or default


def _int(key, default, lo, hi):
    try:
        return max(lo, min(hi, int(_arg(key, default))))
    except ValueError:
        return default


@bp.get("/api/usage-counts")
def usage_counts():
    try:
        tradebot_db.flush(2)
        return json_response(200, {"requests": tradebot_db.api_request_counts()})
    except Exception as exc:
        return json_response(503, {"error": f"{type(exc).__name__}: {exc}", "requests": []})


@bp.get("/api/trade-control")
def trade_control():
    return json_response(200, control.status())


@bp.get("/api/presets")
def presets():
    return json_response(200, {
        "indices": {k: {"vol_index": v["vol_index"], "dark": v["dark"]} for k, v in INDICES.items()},
        "vol_index_for": VOL_INDEX_FOR,
        "vol_indices": VOL_INDICES,
    })


@bp.get("/api/report")
def report():
    try:
        data = collect_report(
            symbol=_arg("symbol", "SPX"),
            target_dte=_int("dte", 30, 1, 1000),
            dark=_arg("dark", None),
            vol_index=_arg("vol", None),
            strikes_each_side=_int("strikes", 8, 1, 30),
        )
        return json_response(200, data)
    except ValueError as exc:
        return json_response(400, {"error": str(exc)})
    except Exception as exc:
        traceback.print_exc()
        send_slack(f"❗ Dashboard error building the report: {type(exc).__name__}: {exc}")
        return json_response(500, {"error": f"{type(exc).__name__}: {exc}"})


@bp.get("/api/rsi")
def rsi():
    tf_name = _arg("tf", "D")
    tf = TIMEFRAMES.get(tf_name)
    try:
        cfg = resolve_symbol(_arg("symbol", "SPX"))
        if tf is None:
            raise ValueError(f"unknown timeframe {tf_name!r}; use one of {', '.join(TIMEFRAMES)}")
    except ValueError as exc:
        return json_response(400, {"error": str(exc)})
    data = finnhub_exc = None
    if tf["finnhub"]:  # Finnhub has no 4h/12h resolution
        try:
            data = fetch_rsi(config.FINNHUB_API_KEY, symbol=cfg["symbol"],
                             resolution=tf["finnhub"], lookback_days=tf["show_days"])
            data.update(timezone="UTC", source="Finnhub")
        except FinnhubError as exc:
            finnhub_exc = exc
    if data is None:
        # Free Finnhub keys get 403 on /indicator - compute RSI from Yahoo bars instead.
        try:
            data = fetch_rsi_yahoo(cfg["yahoo"], tf_name, ema_periods=EMA_PERIODS)
            data["source"] = f"Yahoo {cfg['yahoo']}"
        except FinnhubError as exc:
            return json_response(502, {"error": f"{finnhub_exc} Fallback failed: {exc}" if finnhub_exc else str(exc)})
    # EMAs: Twelve Data when available, else the ones computed locally from the Yahoo bars.
    # The first Twelve Data failure (missing key, plan, rate limit, symbol) applies to the rest
    # too, so stop calling it rather than spend more credits.
    local = data.get("ema", {})
    data["ema"], data["ema_source"], td_error = {}, {}, None
    for period in EMA_PERIODS:
        if td_error is None:
            try:
                data["ema"][period] = ema_for_bars(config.TWELVEDATA_API_KEY, cfg["symbol"], tf_name,
                                                   data["timestamp"], data["close"], data["timezone"], period)
                data["ema_source"][period] = "Twelve Data"
                continue
            except TwelveDataError as exc:
                td_error = exc
        fallback = local.get(period)
        usable = fallback is not None and any(v is not None for v in fallback)
        data["ema"][period] = fallback if usable else [None] * len(data["timestamp"])
        data["ema_source"][period] = "calculated" if usable else "unavailable"
    if td_error is not None:
        data["ema_note"] = str(td_error)
    return json_response(200, data)
