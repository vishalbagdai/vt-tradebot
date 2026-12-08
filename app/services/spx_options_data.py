#!/usr/bin/env python3
"""
Free options-data collector (SPX by default, any optionable symbol supported).

Collects, in one run, using only free / public endpoints:
  1. Current ATM implied volatility          -> Yahoo Finance (unofficial options API, cookie+crumb)
  2. 1-year historical IV                     -> AlphaQuery (as requested); falls back to a CBOE
                                                 volatility index (VIX for SPX, VXN for NDX, ...)
  3. IV Rank                                  -> calculated
  4. IV Percentile                            -> calculated
  5. ATM Greeks (Delta, Gamma, Theta, Vega)   -> TastyTrade (as requested); falls back to CBOE delayed quotes
  6. Dark-pool (ATS) volume                   -> FINRA OTC Transparency (weeklySummary dataset)

Notes on the requested sources (verified 2026-09):
  - AlphaQuery's /data/iv-history URL returns 404. The fallback is the CBOE volatility index that
    tracks the underlying (VIX is the market-standard 30-day implied volatility of SPX).
  - TastyTrade's /option-chains endpoint requires an authenticated session (it returns 401 without one),
    and its REST chain does not include Greeks anyway (those are streamed over DXLink). If you set
    TASTYTRADE_SESSION_TOKEN the script will try it; otherwise it uses CBOE's free delayed quotes,
    which include IV and Greeks for every contract.
  - FINRA has no "ATSData" dataset (404); ATS data lives in otcMarket/weeklySummary. Indices (SPX,
    NDX, ...) never trade on an ATS, so their tracking ETF (SPY, QQQ, ...) is reported as the proxy.
    FINRA publishes ATS data with a 2-4 week delay.

Dependencies: requests, pandas, numpy (plus the standard library).
Usage:        python -m app.services.spx_options_data [--symbol SPX] [--dte 30] [--dark SPY] [--vol-index VIX] [--json]
Web UI:       python main.py
"""

import argparse
import io
import json
import math
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests
from app.services.api_usage import tracked_request

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
TIMEOUT = 20

# Cash-settled indices: Yahoo symbol, CBOE chain symbol, CBOE volatility index, ATS proxy ETF.
INDICES = {
    "SPX": {"yahoo": "^SPX", "cboe": "_SPX", "vol_index": "VIX", "dark": "SPY"},
    "XSP": {"yahoo": "^XSP", "cboe": "_XSP", "vol_index": "VIX", "dark": "SPY"},
    "NDX": {"yahoo": "^NDX", "cboe": "_NDX", "vol_index": "VXN", "dark": "QQQ"},
    "RUT": {"yahoo": "^RUT", "cboe": "_RUT", "vol_index": "RVX", "dark": "IWM"},
    "DJX": {"yahoo": "^DJX", "cboe": "_DJX", "vol_index": "VXD", "dark": "DIA"},
}
# CBOE publishes free daily history for these volatility indices.
VOL_INDEX_FOR = {
    "SPY": "VIX", "QQQ": "VXN", "IWM": "RVX", "DIA": "VXD",
    "AAPL": "VXAPL", "AMZN": "VXAZN", "GOOG": "VXGOG", "GOOGL": "VXGOG",
    "GS": "VXGS", "IBM": "VXIBM", "EEM": "VXEEM", "GLD": "GVZ", "USO": "OVX",
}
VOL_INDICES = sorted(set(VOL_INDEX_FOR.values()) | {"VIX9D", "VIX3M"})

SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
OCC_RE = re.compile(r"^(.*?)(\d{6})([CP])(\d{8})$")


def resolve_symbol(symbol, dark=None, vol_index=None):
    symbol = (symbol or "SPX").strip().upper().lstrip("^")
    if not SYMBOL_RE.match(symbol):
        raise ValueError(f"invalid symbol: {symbol!r}")
    for name, value in (("dark-pool symbol", dark), ("volatility index", vol_index)):
        if value and not SYMBOL_RE.match(value.strip().upper().lstrip("^")):
            raise ValueError(f"invalid {name}: {value!r}")
    base = INDICES.get(symbol, {
        "yahoo": symbol, "cboe": symbol, "vol_index": VOL_INDEX_FOR.get(symbol), "dark": symbol,
    })
    return {
        "symbol": symbol,
        "is_index": symbol in INDICES,
        "yahoo": base["yahoo"],
        "cboe": base["cboe"],
        "vol_index": (vol_index.strip().upper().lstrip("^") if vol_index else base["vol_index"]),
        "dark": (dark.strip().upper() if dark else base["dark"]),
    }


def _num(value):
    """float or None (JSON-safe)."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def _new_session():
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    return s


class Collector:
    def __init__(self, symbol="SPX", target_dte=30, dark=None, vol_index=None, strikes_each_side=8):
        self.cfg = resolve_symbol(symbol, dark, vol_index)
        self.target_dte = max(1, int(target_dte))
        self.strikes_each_side = max(1, min(30, int(strikes_each_side)))
        self.notes = []

    def note(self, source, level, message):
        """level: ok | fallback | failed | info"""
        self.notes.append({"source": source, "level": level, "message": str(message)})
        print(f"[{level}] {source}: {message}", file=sys.stderr)

    # ------------------------------------------------------------------ #
    # 1. Current IV from Yahoo Finance
    # ------------------------------------------------------------------ #
    def fetch_yahoo(self):
        s = _new_session()
        try:
            tracked_request("Yahoo Finance", "GET consent cookie", s.get,
                            "https://fc.yahoo.com", timeout=TIMEOUT)  # 404 is expected
            crumb = tracked_request("Yahoo Finance", "GET /v1/test/getcrumb", s.get,
                                    "https://query2.finance.yahoo.com/v1/test/getcrumb",
                                    timeout=TIMEOUT).text.strip()
            if not crumb or "<" in crumb:
                raise ValueError("could not obtain Yahoo crumb")
            url = f"https://query2.finance.yahoo.com/v7/finance/options/{requests.utils.quote(self.cfg['yahoo'])}"

            def chain(expiry=None):
                params = {"crumb": crumb, **({"date": expiry} if expiry else {})}
                r = tracked_request("Yahoo Finance", "GET /v7/finance/options", s.get, url,
                                    params=params, timeout=TIMEOUT)
                r.raise_for_status()
                result = r.json()["optionChain"]["result"]
                if not result:
                    raise ValueError(f"no option chain for {self.cfg['yahoo']}")
                return result[0]

            first = chain()
            quote = first.get("quote", {})
            spot = quote.get("regularMarketPrice")
            expiries = first.get("expirationDates") or []
            if not expiries or spot is None:
                raise ValueError("missing expirations or spot price")
            now = datetime.now(timezone.utc).timestamp()
            future = [e for e in expiries if (e - now) / 86400 >= 1]
            expiry = min(future or expiries, key=lambda e: abs((e - now) / 86400 - self.target_dte))

            calls = pd.DataFrame(chain(expiry)["options"][0].get("calls", []))
            if calls.empty or "impliedVolatility" not in calls:
                raise ValueError("no calls returned")
            calls = calls.dropna(subset=["strike", "impliedVolatility"])
            calls = calls[calls["impliedVolatility"] > 0.03]
            # Outside market hours Yahoo zeroes bid/ask and reports near-zero IVs; prefer quoted contracts.
            if {"bid", "ask"}.issubset(calls.columns):
                quoted = calls[(calls["bid"] > 0) & (calls["ask"] > 0)]
                if not quoted.empty:
                    calls = quoted
            if calls.empty:
                raise ValueError("no calls with valid IV")
            atm = calls.iloc[(calls["strike"] - spot).abs().argmin()]
            market_time = quote.get("regularMarketTime")
            self.note("Yahoo Finance", "ok", f"ATM call IV for {self.cfg['yahoo']}")
            return {
                "source": "Yahoo Finance",
                "spot": _num(spot),
                "expiry": datetime.fromtimestamp(expiry, tz=timezone.utc).date().isoformat(),
                "strike": _num(atm["strike"]),
                "iv": _num(atm["impliedVolatility"]),
                "as_of": datetime.fromtimestamp(market_time).isoformat(timespec="minutes") if market_time else None,
            }
        except Exception as exc:
            self.note("Yahoo Finance", "failed", exc)
            return None

    # ------------------------------------------------------------------ #
    # 2. Historical IV (1 year) + current value of the volatility index
    # ------------------------------------------------------------------ #
    def _alphaquery(self):
        s = _new_session()
        r = tracked_request("AlphaQuery", "GET /data/iv-history", s.get,
                    "https://www.alphaquery.com/data/iv-history",
                    params={"symbol": self.cfg["symbol"], "days": 365}, timeout=TIMEOUT)
        r.raise_for_status()
        df = pd.read_csv(io.StringIO(r.text))
        df.columns = [c.strip().lower() for c in df.columns]
        date_col = next(c for c in df.columns if "date" in c)
        iv_col = next(c for c in df.columns if "iv" in c or "volatility" in c)
        series = pd.Series(pd.to_numeric(df[iv_col], errors="coerce").values,
                           index=pd.to_datetime(df[date_col], errors="coerce")).dropna()
        if series.empty:
            raise ValueError("AlphaQuery returned no usable rows")
        return (series / 100.0 if series.median() > 3 else series).sort_index()

    def _vol_index_history(self, index):
        s = _new_session()
        r = tracked_request("CBOE", "GET /us_indices/daily_prices/*_History.csv", s.get,
                    f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{index}_History.csv",
                    timeout=TIMEOUT)
        r.raise_for_status()
        df = pd.read_csv(io.StringIO(r.text))
        value_col = "CLOSE" if "CLOSE" in df.columns else df.columns[-1]  # GVZ/OVX files are DATE,<NAME>
        df["DATE"] = pd.to_datetime(df["DATE"], format="%m/%d/%Y", errors="coerce")
        df[value_col] = pd.to_numeric(df[value_col], errors="coerce")
        df = df.dropna(subset=["DATE", value_col])
        if df.empty:
            raise ValueError(f"{index} history is empty")
        df = df[df["DATE"] > df["DATE"].max() - pd.Timedelta(days=365)]
        return pd.Series(df[value_col].values / 100.0, index=df["DATE"]).sort_index()

    def _vol_index_current(self, index):
        """Latest value of the vol index: Yahoo chart (intraday) first, then CBOE delayed quote."""
        s = _new_session()
        try:
            r = tracked_request("Yahoo Finance", "GET /v8/finance/chart (volatility index)", s.get,
                                f"https://query2.finance.yahoo.com/v8/finance/chart/%5E{index}",
                                params={"range": "1d", "interval": "1d"}, timeout=TIMEOUT)
            r.raise_for_status()
            meta = r.json()["chart"]["result"][0]["meta"]
            return {"value": meta["regularMarketPrice"] / 100.0, "source": f"Yahoo ^{index}",
                    "as_of": datetime.fromtimestamp(meta["regularMarketTime"]).isoformat(timespec="minutes")}
        except Exception as exc:
            self.note(f"{index} live quote", "fallback", f"Yahoo failed ({exc}); trying CBOE")
        r = tracked_request("CBOE", "GET /delayed_quotes/quotes", s.get,
                    f"https://cdn.cboe.com/api/global/delayed_quotes/quotes/_{index}.json",
                    timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()["data"]
        return {"value": float(data["current_price"]) / 100.0, "source": f"CBOE {index}",
                "as_of": data.get("last_trade_time") or r.json().get("timestamp")}

    def fetch_history(self):
        try:
            series = self._alphaquery()
            self.note("AlphaQuery", "ok", "1-year IV history")
            return {"source": "AlphaQuery", "kind": "iv", "series": series, "current": None}
        except Exception as exc:
            self.note("AlphaQuery", "fallback", f"IV history failed ({exc})")
        index = self.cfg["vol_index"]
        if not index:
            self.note("IV history", "failed",
                      f"no free volatility index is mapped to {self.cfg['symbol']}; set one under Advanced")
            return None
        try:
            series = self._vol_index_history(index)
            self.note(f"CBOE {index}", "ok", f"1-year {index} history used as IV history")
        except Exception as exc:
            self.note(f"CBOE {index}", "failed", exc)
            return None
        try:
            current = self._vol_index_current(index)
        except Exception as exc:
            self.note(f"{index} live quote", "fallback", f"{exc}; using last daily close")
            current = {"value": float(series.iloc[-1]), "source": f"CBOE {index} last close",
                       "as_of": series.index[-1].date().isoformat()}
        return {"source": f"CBOE {index} history", "kind": "vol_index", "index": index,
                "series": series, "current": current}

    # ------------------------------------------------------------------ #
    # 5. Option chain + ATM Greeks
    # ------------------------------------------------------------------ #
    def _tastytrade(self):
        """TastyTrade requires an authenticated session and does not return Greeks over REST."""
        token = os.environ.get("TASTYTRADE_SESSION_TOKEN")
        headers = {"Authorization": token} if token else {}
        s = _new_session()
        r = tracked_request("Tastytrade", "GET /option-chains", s.get,
                    f"https://api.tastytrade.com/option-chains/{self.cfg['symbol']}",
                    headers=headers, timeout=TIMEOUT)
        if r.status_code in (401, 403):
            raise PermissionError(f"HTTP {r.status_code}: authentication required")
        r.raise_for_status()
        items = r.json().get("data", {}).get("items", [])
        greek_keys = {"delta", "gamma", "theta", "vega"}
        rows = [i for i in items if greek_keys.issubset(i.keys())]
        if not rows:
            raise ValueError("chain has no Greeks (they are only streamed via DXLink)")
        df = pd.DataFrame(rows)
        df["strike"] = pd.to_numeric(df["strike-price"], errors="coerce")
        spot = float(df["underlying-price"].iloc[0])
        atm = df.iloc[(df["strike"] - spot).abs().argmin()]
        return {
            "source": "TastyTrade", "spot": spot, "contract": atm.get("symbol"),
            "expiry": atm.get("expiration-date"), "strike": _num(atm["strike"]),
            "iv": _num(atm.get("implied-volatility")), "as_of": None,
            **{k: _num(atm[k]) for k in greek_keys},
        }

    def _cboe_chain(self):
        s = _new_session()
        r = tracked_request("CBOE", "GET /delayed_quotes/options", s.get,
                    f"https://cdn.cboe.com/api/global/delayed_quotes/options/{self.cfg['cboe']}.json",
                    timeout=TIMEOUT)
        if r.status_code in (403, 404):
            raise ValueError(f"CBOE has no option chain for {self.cfg['cboe']}")
        r.raise_for_status()
        payload = r.json()
        data = payload["data"]
        df = pd.DataFrame(data["options"])
        parts = df["option"].str.extract(OCC_RE)
        parts.columns = ["root", "exp", "cp", "strike"]
        df = pd.concat([df, parts], axis=1).dropna(subset=["exp"])
        df = df[~df["root"].str[-1].str.isdigit()]  # drop adjusted (non-standard) contracts
        df["expiry"] = pd.to_datetime(df["exp"], format="%y%m%d", errors="coerce")
        df["strike"] = df["strike"].astype(float) / 1000.0
        df["dte"] = (df["expiry"] - pd.Timestamp(date.today())).dt.days
        return df, data, payload.get("timestamp")

    def fetch_chain(self):
        """Returns (greeks, chain_table, smile)."""
        tasty = None
        try:
            tasty = self._tastytrade()
            self.note("TastyTrade", "ok", "ATM Greeks")
        except Exception as exc:
            self.note("TastyTrade", "fallback", f"{exc}; using CBOE delayed quotes")

        try:
            df, data, stamp = self._cboe_chain()
        except Exception as exc:
            self.note("CBOE options", "failed", exc)
            return tasty, None, None

        spot = float(data["current_price"])
        valid = df[(df["dte"] >= 1) & (df["iv"] > 0)]
        if valid.empty:
            self.note("CBOE options", "failed", "no contracts with valid IV")
            return tasty, None, None
        target_exp = valid.loc[(valid["dte"] - self.target_dte).abs().idxmin(), "expiry"]
        exp_df = df[df["expiry"] == target_exp]
        calls = exp_df[exp_df["cp"] == "C"].set_index("strike")
        puts = exp_df[exp_df["cp"] == "P"].set_index("strike")
        calls = calls[~calls.index.duplicated()]
        puts = puts[~puts.index.duplicated()]

        good_calls = calls[calls["iv"] > 0]
        atm_strike = float(good_calls.index[np.abs(good_calls.index - spot).argmin()])
        atm = good_calls.loc[atm_strike]
        as_of = data.get("last_trade_time") or stamp
        greeks = tasty or {
            "source": "CBOE delayed quotes",
            "spot": spot,
            "contract": atm["option"],
            "expiry": target_exp.date().isoformat(),
            "dte": int(atm["dte"]),
            "strike": atm_strike,
            "iv": _num(atm["iv"]),
            "delta": _num(atm["delta"]), "gamma": _num(atm["gamma"]),
            "theta": _num(atm["theta"]), "vega": _num(atm["vega"]), "rho": _num(atm.get("rho")),
            "bid": _num(atm["bid"]), "ask": _num(atm["ask"]),
            "as_of": as_of,
        }
        greeks["iv30"] = _num(data.get("iv30"))
        greeks["cboe_spot"] = spot
        self.note("CBOE options", "ok", f"{len(df):,} contracts, expiry {target_exp.date()}")

        strikes = sorted(set(calls.index) & set(puts.index))
        if not strikes:
            return greeks, None, None
        idx = int(np.abs(np.array(strikes) - spot).argmin())
        n = self.strikes_each_side
        near = strikes[max(0, idx - n): idx + n + 1]

        def side(frame, k, prefix):
            row = frame.loc[k]
            return {f"{prefix}_symbol": row["option"]} | {f"{prefix}_{f}": _num(row.get(src)) for f, src in (
                ("bid", "bid"), ("ask", "ask"), ("iv", "iv"), ("delta", "delta"), ("gamma", "gamma"),
                ("theta", "theta"), ("vega", "vega"), ("oi", "open_interest"), ("volume", "volume"))}

        table = {
            "expiry": target_exp.date().isoformat(),
            "dte": int(exp_df["dte"].iloc[0]),
            "spot": spot,
            "atm_strike": atm_strike,
            "rows": [{"strike": k, **side(calls, k, "call"), **side(puts, k, "put")} for k in near],
        }

        band = [k for k in strikes if abs(k - spot) / spot <= 0.10]
        smile = {
            "expiry": target_exp.date().isoformat(),
            "spot": spot,
            "points": [
                {"strike": k,
                 "call_iv": _num(calls.loc[k, "iv"]) if 0 < calls.loc[k, "iv"] < 3 else None,
                 "put_iv": _num(puts.loc[k, "iv"]) if 0 < puts.loc[k, "iv"] < 3 else None}
                for k in band
            ],
        }
        return greeks, table, smile

    # ------------------------------------------------------------------ #
    # 6. Dark-pool (ATS) volume from FINRA
    # ------------------------------------------------------------------ #
    def _finra(self, dataset, symbol, weeks_back=12):
        start = (date.today() - timedelta(weeks=weeks_back)).isoformat()
        payload = {
            "limit": 500,
            "dateRangeFilters": [{"fieldName": "weekStartDate", "startDate": start,
                                  "endDate": date.today().isoformat()}],
            "compareFilters": [
                {"compareType": "EQUAL", "fieldName": "issueSymbolIdentifier", "fieldValue": symbol},
                {"compareType": "EQUAL", "fieldName": "summaryTypeCode", "fieldValue": "ATS_W_SMBL"},
            ],
        }
        s = _new_session()
        r = tracked_request("FINRA", f"POST /data/group/otcMarket/name/{dataset}", s.post,
                    f"https://api.finra.org/data/group/otcMarket/name/{dataset}", json=payload,
                    headers={"Accept": "application/json"}, timeout=TIMEOUT)
        if r.status_code == 204 or not r.text.strip():
            return pd.DataFrame()
        r.raise_for_status()
        return pd.DataFrame(r.json())

    def fetch_dark_pool(self):
        candidates = [self.cfg["symbol"]] + ([self.cfg["dark"]] if self.cfg["dark"] != self.cfg["symbol"] else [])
        for dataset in ("ATSData", "weeklySummary"):
            for symbol in candidates:
                try:
                    df = self._finra(dataset, symbol)
                except Exception as exc:
                    self.note(f"FINRA {dataset}", "fallback" if dataset == "ATSData" else "failed", exc)
                    break  # dataset itself is unavailable; try the next one
                if df.empty:
                    self.note(f"FINRA {dataset}", "info", f"no ATS rows for {symbol}")
                    continue
                df["weekStartDate"] = pd.to_datetime(df["weekStartDate"])
                weekly = (df.groupby("weekStartDate")[["totalWeeklyShareQuantity", "totalWeeklyTradeCount"]]
                          .sum().sort_index())
                last = weekly.iloc[-1]
                self.note(f"FINRA {dataset}", "ok", f"{len(weekly)} weeks of ATS volume for {symbol}")
                return {
                    "source": f"FINRA otcMarket/{dataset}",
                    "symbol": symbol,
                    "is_proxy": symbol != self.cfg["symbol"],
                    "week_start": weekly.index[-1].date().isoformat(),
                    "shares": int(last["totalWeeklyShareQuantity"]),
                    "trades": int(last["totalWeeklyTradeCount"]),
                    "avg_shares": float(weekly["totalWeeklyShareQuantity"].mean()),
                    "weeks": [{"week": d.date().isoformat(), "shares": int(r["totalWeeklyShareQuantity"]),
                               "trades": int(r["totalWeeklyTradeCount"])} for d, r in weekly.iterrows()],
                }
        return None

    # ------------------------------------------------------------------ #
    # Assemble
    # ------------------------------------------------------------------ #
    def run(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_yahoo = pool.submit(self.fetch_yahoo)
            f_hist = pool.submit(self.fetch_history)
            f_chain = pool.submit(self.fetch_chain)
            f_dark = pool.submit(self.fetch_dark_pool)
            yahoo, hist, (greeks, table, smile), dark = (
                f_yahoo.result(), f_hist.result(), f_chain.result(), f_dark.result())

        if yahoo and greeks and yahoo["iv"] and greeks.get("iv"):
            ratio = yahoo["iv"] / greeks["iv"]
            if not 0.5 <= ratio <= 2.0:
                self.note("Yahoo Finance", "fallback",
                          f"ATM IV {yahoo['iv']:.2%} is implausible vs. {greeks['source']} {greeks['iv']:.2%}; "
                          f"using {greeks['source']}")
                yahoo = None
        if yahoo:
            current = {"value": yahoo["iv"], "source": yahoo["source"], "spot": yahoo["spot"],
                       "strike": yahoo["strike"], "expiry": yahoo["expiry"], "as_of": yahoo["as_of"]}
        elif greeks:
            current = {"value": greeks["iv"], "source": greeks["source"], "spot": greeks["spot"],
                       "strike": greeks["strike"], "expiry": greeks["expiry"], "as_of": greeks.get("as_of")}
        else:
            current = None

        history = rank = None
        if hist is not None:
            series = hist["series"]
            # A volatility index embeds the skew premium and runs above ATM IV, so rank like-for-like:
            # the index's current level against its own history.
            if hist["kind"] == "vol_index":
                basis_value = hist["current"]["value"]
                basis = f"{hist['index']} now ({hist['current']['source']}) vs. its 1-year range"
            else:
                basis_value = current["value"] if current else None
                basis = "current ATM IV vs. 1-year IV history"
            lo, hi = float(series.min()), float(series.max())
            rank = {
                "basis": basis,
                "value": basis_value,
                "iv_rank": (basis_value - lo) / (hi - lo) * 100.0 if basis_value is not None and hi > lo else None,
                "iv_percentile": float((series < basis_value).sum()) / len(series) * 100.0
                if basis_value is not None else None,
            }
            history = {
                "source": hist["source"],
                "index": hist.get("index"),
                "current": hist["current"],
                "min": lo, "max": hi, "latest": float(series.iloc[-1]),
                "start": series.index.min().date().isoformat(),
                "end": series.index.max().date().isoformat(),
                "days": int(len(series)),
                "points": [{"date": d.date().isoformat(), "value": _num(v)} for d, v in series.items()],
            }

        freshness = []
        if yahoo and yahoo.get("as_of"):
            freshness.append({"source": "Yahoo spot / IV", "as_of": yahoo["as_of"]})
        if greeks and greeks.get("as_of"):
            freshness.append({"source": f"{greeks['source']} (Greeks)", "as_of": greeks["as_of"]})
        if history and history["current"] and history["current"].get("as_of"):
            freshness.append({"source": history["current"]["source"], "as_of": history["current"]["as_of"]})
        if history:
            freshness.append({"source": f"{history['source']} (daily)", "as_of": history["end"], "daily": True})
        if dark:
            freshness.append({"source": "FINRA ATS (weekly, 2-4 wk lag)", "as_of": dark["week_start"], "lagged": True})
        live_dates = {str(f["as_of"])[:10] for f in freshness if not f.get("daily") and not f.get("lagged")}

        return {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "config": {**self.cfg, "target_dte": self.target_dte, "strikes_each_side": self.strikes_each_side},
            "current_iv": current,
            "history": history,
            "rank": rank,
            "greeks": greeks,
            "chain": table,
            "smile": smile,
            "dark_pool": dark,
            "freshness": {"sources": freshness, "mismatch": len(live_dates) > 1},
            "notes": self.notes,
        }


def collect_report(symbol="SPX", target_dte=30, dark=None, vol_index=None, strikes_each_side=8):
    return Collector(symbol, target_dte, dark, vol_index, strikes_each_side).run()


# --------------------------------------------------------------------------- #
# Text report
# --------------------------------------------------------------------------- #
def fmt(value, spec=".4f", suffix=""):
    return "N/A" if value is None else f"{value:{spec}}{suffix}"


def pct(value):
    return fmt(value * 100 if value is not None else None, ".2f", "%")


def print_report(rep):
    cfg = rep["config"]
    line = "=" * 64
    print(line)
    print(f" {cfg['symbol']} OPTIONS DATA REPORT  -  {rep['generated_at'].replace('T', ' ')}")
    print(line)

    cur = rep["current_iv"]
    print("\n[Implied Volatility]")
    if cur:
        print(f"  Spot                    : {fmt(cur['spot'], ',.2f')}")
        print(f"  ATM call                : {fmt(cur['strike'], ',.2f')} exp {cur['expiry']}")
        print(f"  Current IV              : {pct(cur['value'])}  ({cur['source']})")
    else:
        print("  Current IV              : N/A")

    hist, rank = rep["history"], rep["rank"]
    print("\n[IV History - 1 year]")
    if hist:
        print(f"  Source                  : {hist['source']}")
        print(f"  Days of data            : {hist['days']}  ({hist['start']} to {hist['end']})")
        print(f"  Min / Max IV            : {pct(hist['min'])} / {pct(hist['max'])}")
        print(f"  Rank basis              : {rank['basis']} = {pct(rank['value'])}")
        print(f"  IV Rank                 : {fmt(rank['iv_rank'], '.2f')}")
        print(f"  IV Percentile           : {fmt(rank['iv_percentile'], '.2f', '%')}")
    else:
        print("  Unavailable (IV Rank / IV Percentile cannot be computed)")

    g = rep["greeks"]
    print("\n[ATM Option Greeks]")
    if g:
        print(f"  Source                  : {g['source']}")
        print(f"  Contract                : {g['contract']}  (strike {g['strike']:,.2f}, exp {g['expiry']})")
        for k in ("delta", "gamma", "theta", "vega"):
            print(f"  {k.capitalize():<24}: {fmt(g[k], '.6f' if k == 'gamma' else '.4f')}")
        label = "ATM IV (TastyTrade)" if g["source"] == "TastyTrade" else "ATM IV (TastyTrade)*"
        print(f"  {label:<24}: {pct(g['iv'])}")
        if g["source"] != "TastyTrade":
            print(f"   * TastyTrade unavailable without auth; value from {g['source']}")
        if g.get("iv30") is not None:
            print(f"  IV30 (CBOE)             : {fmt(g['iv30'], '.2f', '%')}")
    else:
        print("  Unavailable")

    d = rep["dark_pool"]
    print("\n[Dark Pool (ATS) Volume]")
    if d:
        note = f"  (proxy for {cfg['symbol']})" if d["is_proxy"] else ""
        print(f"  Source                  : {d['source']}")
        print(f"  Symbol                  : {d['symbol']}{note}")
        print(f"  Latest week starting    : {d['week_start']}")
        print(f"  Shares traded           : {d['shares']:,}")
        print(f"  Trades                  : {d['trades']:,}")
        print(f"  {'Avg weekly shares (' + str(len(d['weeks'])) + 'w)':<24}: {d['avg_shares']:,.0f}")
    else:
        print("  Unavailable")

    if rep["freshness"]["mismatch"]:
        print("\n[!] Sources are from different trading days:")
        for f in rep["freshness"]["sources"]:
            print(f"    {f['source']:<36} {f['as_of']}")
    print("\n" + line)


def main():
    p = argparse.ArgumentParser(description="Collect free options data for an index or stock.")
    p.add_argument("--symbol", default="SPX", help="underlying, e.g. SPX, NDX, RUT, SPY, AAPL (default SPX)")
    p.add_argument("--dte", type=int, default=30, help="target days to expiry for the ATM option (default 30)")
    p.add_argument("--dark", help="symbol for dark-pool volume (default: the tracking ETF for indices)")
    p.add_argument("--vol-index", help="CBOE volatility index for IV history, e.g. VIX, VXN, VXAPL")
    p.add_argument("--json", action="store_true", help="print the raw JSON report instead of text")
    args = p.parse_args()
    rep = collect_report(args.symbol, args.dte, args.dark, args.vol_index)
    if args.json:
        print(json.dumps(rep, indent=2, default=str))
    else:
        print_report(rep)


if __name__ == "__main__":
    main()
