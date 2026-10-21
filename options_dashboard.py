#!/usr/bin/env python3
"""
Local web dashboard for spx_options_data.py, with a Tastytrade order ticket.

Serves dashboard.html, a JSON endpoint that runs the collector on demand (so the report can be
refreshed with a button click for any symbol), and /api/tasty/* endpoints that preview, place and
cancel limit orders through tasty_trading.py. Uses only the standard library on top of
requests, pandas and numpy.

Trading endpoints only accept requests from the dashboard page itself: each server run embeds a
random token in the page, and POSTs must carry it plus a matching Origin/Host.

Usage:  python options_dashboard.py [--port 8765] [--no-browser]
Then open http://127.0.0.1:8765
Tastytrade credentials and settings live in ./.env (generated on first run) - see tasty_trading.py.

Trade controls (trade_control.py) are checked before every order: stop / pause / hold / safe-only mode,
changed by typing them in Slack (slack_commands.py), by writing commands.json, or with
`python trade_control.py <command>`. Every command is acknowledged on Slack once applied. Orders, blocks,
control changes and errors are posted to Slack (notify_slack.py) when SLACK_WEBHOOK is set.
Credentials and API keys are Windows environment variables read through config.py.

The SPX iron-condor strategy (spx_condor.py) runs in the background while the dashboard is up; manage it and
its settings on the Strategy page at /strategy (see spx_settings.py).
The momentum scaling strategy on SPY / QQQ / TQQQ shares (momentum_scaling.py) runs alongside it; manage it on the
Momentum page at /momentum (see momentum_settings.py).
The Strategy Builder (strategy_builder/) runs a configurable rule-based strategy - momentum, day/swing trading,
trend following, mean reversion or custom rules - built and managed on the Strategy Builder page at /builder.

Everything is also recorded in the MySQL trade database (tradebot_db.py): this run, strategy scans and trades,
every order sent from the ticket (including dry runs, previews, blocks and rejections), settings and control
changes. Set MYSQL_USER / MYSQL_PASSWORD in .env to turn it on. Recording never delays or blocks an order.
"""

import argparse
import json
import secrets
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    import config
except RuntimeError as exc:  # a required Windows environment variable is missing
    sys.exit(f"{exc} Set it (e.g. setx NAME value), open a NEW terminal so it is picked up, and start again.")
from finnhub_rsi import TIMEFRAMES, FinnhubError, fetch_rsi, fetch_rsi_yahoo
from notify_slack import flush as flush_slack
from notify_slack import identity, send_slack, webhook_url
import momentum_settings
import spx_settings
import tradebot_db
from momentum_scaling import MomentumEngine
from strategy_builder import config as builder_config
from strategy_builder.engine import BuilderEngine
from strategy_builder.web.api import BuilderApi, render_page as render_builder_page
from spx_condor import SpxCondorEngine
from slack_commands import SlackCommandListener
from spx_options_data import INDICES, VOL_INDEX_FOR, VOL_INDICES, collect_report, resolve_symbol
from tasty_trading import TastyError, TastyTrader, TradingDisabled
from trade_control import COMMANDS_FILE, CommandWatcher, TradeControl
from twelvedata_ema import TwelveDataError, ema_for_bars

EMA_PERIODS = (20, 50, 100, 200)

HERE = Path(__file__).resolve().parent
PAGE = HERE / "dashboard.html"
STRATEGY_PAGE = HERE / "strategy.html"
MOMENTUM_PAGE = HERE / "momentum.html"
USAGE_PAGE = HERE / "usage.html"
TRADE_TOKEN = secrets.token_urlsafe(24)  # per server run; embedded in the page, required on trading calls
MAX_BODY = 16 * 1024
trader = TastyTrader()
control = TradeControl()
_last_auth_alert = 0.0


def _auth_alert(exc):
    """Slack alert when the Tastytrade OAuth refresh / login fails, at most every 10 minutes."""
    global _last_auth_alert
    if time.monotonic() - _last_auth_alert >= 600 or not _last_auth_alert:
        _last_auth_alert = time.monotonic()
        send_slack(f"❗ Tastytrade {'OAuth refresh' if trader.oauth else 'login'} failed: {exc}")


trader.on_auth_error = _auth_alert
engine = SpxCondorEngine(trader, control)
momentum = MomentumEngine(trader, control)
builder = BuilderEngine(trader, control)
builder_api = BuilderApi(builder)


def _order_mode():
    """'live' when the ticket sends real orders (DRY_RUN=false), else 'paper' - for the trade database."""
    return "paper" if trader.dry_run else "live"


def describe_ticket(ticket):
    """One-line order summary for Slack, e.g. 'Buy to Open 1x SPXW261023C07760000 @ 12.30 Debit'."""
    qty = ticket.get("quantity")
    legs = " / ".join(f"{l.get('action')} {qty}x {str(l.get('symbol') or '').replace(' ', '')}"
                      for l in ticket.get("legs") or [])
    try:
        price = f" @ {float(ticket.get('price')):.2f}"
    except (TypeError, ValueError):
        price = ""
    return f"{legs or 'order'}{price} {ticket.get('price_effect') or ''}".strip()


def _int(params, key, default, lo, hi):
    try:
        return max(lo, min(hi, int(params.get(key, [default])[0])))
    except ValueError:
        return default


class Handler(BaseHTTPRequestHandler):
    server_version = "OptionsDashboard/1.0"

    def _send(self, status, body, content_type):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj, default=str), "application/json; charset=utf-8")

    def do_GET(self):
        url = urlparse(self.path)
        params = parse_qs(url.query)

        if url.path == "/builder":
            self._send(200, render_builder_page(TRADE_TOKEN), "text/html; charset=utf-8")
        elif url.path in ("/", "/index.html", "/strategy", "/momentum", "/usage"):
            # Read on every request so edits to the page show up on refresh.
            path = {"/strategy": STRATEGY_PAGE, "/momentum": MOMENTUM_PAGE, "/usage": USAGE_PAGE}.get(url.path, PAGE)
            page = path.read_text(encoding="utf-8").replace("__TRADE_TOKEN__", TRADE_TOKEN)
            self._send(200, page, "text/html; charset=utf-8")
        elif url.path == "/api/usage-counts":
            try:
                tradebot_db.flush(2)
                self._json(200, {"requests": tradebot_db.api_request_counts()})
            except Exception as exc:
                self._json(503, {"error": f"{type(exc).__name__}: {exc}", "requests": []})
        elif url.path.startswith("/api/spx/"):
            if not self._trusted(require_token=True):
                return
            if url.path == "/api/spx/state":
                self._spx_guard(engine.snapshot)
            elif url.path == "/api/spx/settings":
                self._spx_guard(spx_settings.describe)
            else:
                self._json(404, {"error": "not found"})
        elif url.path.startswith("/api/builder/"):
            if self._trusted(require_token=True):
                self._json(*builder_api.get(url.path))
        elif url.path.startswith("/api/momentum/"):
            if not self._trusted(require_token=True):
                return
            if url.path == "/api/momentum/state":
                self._spx_guard(momentum.snapshot)
            elif url.path == "/api/momentum/settings":
                self._spx_guard(momentum_settings.describe)
            else:
                self._json(404, {"error": "not found"})
        elif url.path.startswith("/api/tasty/"):
            if not self._trusted(require_token=True):
                return
            self._tasty_get(url.path)
        elif url.path == "/api/trade-control":
            self._json(200, control.status())
        elif url.path == "/api/presets":
            self._json(200, {
                "indices": {k: {"vol_index": v["vol_index"], "dark": v["dark"]} for k, v in INDICES.items()},
                "vol_index_for": VOL_INDEX_FOR,
                "vol_indices": VOL_INDICES,
            })
        elif url.path == "/api/report":
            try:
                report = collect_report(
                    symbol=params.get("symbol", ["SPX"])[0],
                    target_dte=_int(params, "dte", 30, 1, 1000),
                    dark=(params.get("dark", [""])[0] or None),
                    vol_index=(params.get("vol", [""])[0] or None),
                    strikes_each_side=_int(params, "strikes", 8, 1, 30),
                )
                self._json(200, report)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:
                traceback.print_exc()
                send_slack(f"❗ Dashboard error building the report: {type(exc).__name__}: {exc}")
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
        elif url.path == "/api/rsi":
            tf_name = params.get("tf", ["D"])[0]
            tf = TIMEFRAMES.get(tf_name)
            try:
                cfg = resolve_symbol(params.get("symbol", ["SPX"])[0])
                if tf is None:
                    raise ValueError(f"unknown timeframe {tf_name!r}; use one of {', '.join(TIMEFRAMES)}")
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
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
                    self._json(502, {"error": f"{finnhub_exc} Fallback failed: {exc}" if finnhub_exc else str(exc)})
                    return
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
            self._json(200, data)
        else:
            self._send(404, "Not found", "text/plain; charset=utf-8")

    # ---------------- Tastytrade ----------------
    def _trusted(self, require_token):
        """Reject requests that don't come from this dashboard page (CSRF / DNS-rebinding guard)."""
        port = self.server.server_address[1]
        allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if host not in allowed_hosts or (origin is not None and origin not in {f"http://{h}" for h in allowed_hosts}):
            self._json(403, {"error": "request not from the dashboard page"})
            return False
        if require_token and not secrets.compare_digest(self.headers.get("X-Trade-Token", ""), TRADE_TOKEN):
            self._json(403, {"error": "missing or stale trade token - reload the dashboard page"})
            return False
        return True

    def _tasty_guard(self, fn, alert=None):
        """Run fn and send its result as JSON. With `alert`, Tastytrade and unexpected errors go to Slack."""
        try:
            self._json(200, fn())
        except TradingDisabled as exc:
            self._json(503, {"error": str(exc)})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except TastyError as exc:
            if alert:
                send_slack(f"❗ {alert} - Tastytrade rejected it: {exc}")
            self._json(502, {"error": str(exc), "errors": exc.messages})
        except Exception as exc:
            traceback.print_exc()
            send_slack(f"❗ {alert or 'Dashboard error'}: {type(exc).__name__}: {exc}")
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def _place_order(self, ticket):
        """Place an order if the trade controls allow it, announcing the outcome on Slack."""
        summary = describe_ticket(ticket)
        confidence = ticket.get("confidence")  # sent by automated strategies; manual orders have none
        if confidence is not None:
            try:
                confidence = float(confidence)
            except (TypeError, ValueError):
                self._json(400, {"error": "confidence must be a number between 0 and 1"})
                return
        allowed, reason = control.check(confidence)
        if not allowed:
            tradebot_db.record_order(ticket, source="manual", purpose="manual", mode=_order_mode(), blocked=reason)
            send_slack(f"🚫 Trade blocked ({reason}): {summary}")
            self._json(423, {"error": f"Trade blocked: {reason}.", "blocked": True})
            return

        def place():
            result = tradebot_db.place_order(trader, ticket, source="manual", purpose="manual", mode=_order_mode())
            if result.get("dry_run"):
                errors = result.get("errors") or []
                verdict = "rejected" if errors else "validated - not sent"
                send_slack(f"🧪 DRY RUN {verdict}: {summary}" + (f" ({'; '.join(errors)})" if errors else ""))
            else:
                order = result.get("order") or {}
                send_slack(f"✅ Trade executed: {summary} · order #{order.get('id')} {order.get('status') or ''}".rstrip())
            return result

        self._tasty_guard(place, alert=f"Order failed: {summary}")

    # ---------------- SPX strategy ----------------
    def _spx_guard(self, fn):
        try:
            self._json(200, fn())
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:
            traceback.print_exc()
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def _spx_post(self, path, body):
        if path == "/api/spx/settings":
            def save():
                before = spx_settings.load()
                values = spx_settings.save(body.get("values") or {})
                changed = [s["label"] for s in spx_settings.SPEC if before[s["key"]] != values[s["key"]]]
                if changed:
                    engine.log("info", f"Settings changed on the Strategy page: {', '.join(changed)}.",
                               slack=True)
                return spx_settings.describe()
            self._spx_guard(save)
        elif path == "/api/spx/settings/reset":
            def reset():
                spx_settings.reset()
                engine.log("info", "Settings reset to the config.py defaults.", slack=True)
                return spx_settings.describe()
            self._spx_guard(reset)
        elif path == "/api/spx/scan":
            execute = body.get("execute") is True
            if execute and body.get("confirm") is not True:
                self._json(400, {"error": "trade not confirmed"})
                return
            self._spx_guard(lambda: engine.scan(execute=execute))
        elif path == "/api/spx/check":
            self._spx_guard(lambda: {"check": engine.check_position(force=True)})
        elif path == "/api/spx/close":
            if body.get("confirm") is not True:
                self._json(400, {"error": "close not confirmed"})
                return
            self._spx_guard(engine.close_now)
        elif path == "/api/spx/reset-breaker":
            self._spx_guard(lambda: engine.reset_breaker() or {"ok": True})
        else:
            self._json(404, {"error": "not found"})

    # ---------------- momentum strategy ----------------
    def _momentum_post(self, path, body):
        if path == "/api/momentum/settings":
            def save():
                before = momentum_settings.load()
                values = momentum_settings.save(body.get("values") or {})
                changed = [s["label"] for s in momentum_settings.SPEC if before[s["key"]] != values[s["key"]]]
                if changed:
                    momentum.log("info", f"Settings changed on the Momentum page: {', '.join(changed)}.", slack=True)
                return momentum_settings.describe()
            self._spx_guard(save)
        elif path == "/api/momentum/settings/reset":
            def reset():
                momentum_settings.reset()
                momentum.log("info", "Settings reset to the config.py defaults.", slack=True)
                return momentum_settings.describe()
            self._spx_guard(reset)
        elif path == "/api/momentum/scan":
            execute = body.get("execute") is True
            if execute and body.get("confirm") is not True:
                self._json(400, {"error": "trade not confirmed"})
                return
            self._spx_guard(lambda: momentum.scan(execute=execute))
        elif path == "/api/momentum/close-all":
            if body.get("confirm") is not True:
                self._json(400, {"error": "close not confirmed"})
                return
            self._spx_guard(momentum.close_all)
        elif path == "/api/momentum/backtest":
            try:
                days = int(body.get("days") or 5)
            except (TypeError, ValueError):
                self._json(400, {"error": "days must be a whole number"})
                return
            self._spx_guard(lambda: momentum.run_backtest(str(body.get("symbol") or "SPY"), days))
        else:
            self._json(404, {"error": "not found"})

    def _tasty_get(self, path):
        if path == "/api/tasty/status":
            self._json(200, trader.status())
        elif path == "/api/tasty/orders":
            self._tasty_guard(lambda: {"orders": tradebot_db.track_orders(trader.live_orders())})
        elif path.startswith("/api/tasty/order/"):
            self._tasty_guard(lambda: tradebot_db.track_order(trader.get_order(path.rsplit("/", 1)[1])))
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        if not url.path.startswith(("/api/tasty/", "/api/spx/", "/api/momentum/", "/api/builder/")):
            self._json(404, {"error": "not found"})
            return
        if not self._trusted(require_token=True):
            return
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self._json(415, {"error": "expected application/json"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_BODY:
            self._json(400, {"error": "bad request body"})
            return
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            self._json(400, {"error": "invalid JSON"})
            return

        if url.path.startswith("/api/spx/"):
            self._spx_post(url.path, body)
        elif url.path.startswith("/api/momentum/"):
            self._momentum_post(url.path, body)
        elif url.path.startswith("/api/builder/"):
            self._json(*builder_api.post(url.path, body))
        elif url.path == "/api/tasty/preview":
            self._tasty_guard(lambda: tradebot_db.place_order(trader, body, call=trader.preview, source="manual",
                                                              purpose="preview", mode="paper"))
        elif url.path == "/api/tasty/place":
            if body.get("confirm") is not True:
                self._json(400, {"error": "order not confirmed"})
                return
            self._place_order(body)
        elif url.path == "/api/tasty/cancel":
            self._tasty_guard(lambda: tradebot_db.track_order(trader.cancel_order(body.get("id")), cancel=True))
        else:
            self._json(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[http] {self.address_string()} {fmt % args}\n")


def main():
    p = argparse.ArgumentParser(description="Run the options-data web dashboard.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = p.parse_args()

    # On Windows SO_REUSEADDR lets a second process bind a port that is already in use, so a stale
    # dashboard could silently keep answering requests. Fail loudly instead.
    ThreadingHTTPServer.allow_reuse_address = sys.platform != "win32"
    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        sys.exit(f"Port {args.port} is already in use ({exc}). Stop the other dashboard or use --port.")
    url = f"http://{args.host}:{args.port}"
    print(f"Options dashboard running at {url}  (Ctrl+C to stop)", flush=True)
    if trader.env_added:
        print(f"Settings file {trader.env_file}: added {', '.join(trader.env_added)}", flush=True)
    if trader.configured:
        mode = "DRY RUN (orders validated, not sent)" if trader.dry_run else "LIVE (real orders)"
        print(f"Tastytrade: {trader.env} environment, {mode}, max {trader.max_contracts} contract(s)/leg"
              f"  [settings from {trader.env_file}]", flush=True)
    else:
        print("Tastytrade: not configured - set the TASTY_* Windows environment variables and restart", flush=True)
    status = control.status()
    state = ("STOPPED" if not status["trading_enabled"] else
             f"cooldown until {status['cooldown_until']}" if status["cooldown_until"] else "enabled")
    print(f"Trade controls: trading {state}, safe mode {'ON' if status['safe_mode'] else 'off'}"
          f" - send commands via {COMMANDS_FILE.name} or `python trade_control.py <command>`", flush=True)
    who = " ".join(identity().values())
    print(f"Slack notifications: {('on' + (f' as {who}' if who else '')) if webhook_url() else 'off (SLACK_WEBHOOK environment variable is blank)'}",
          flush=True)
    spx = spx_settings.load()
    print(f"SPX condor strategy: {'automatic' if spx['SPX_ENGINE_ENABLED'] else 'manual (automatic trading off)'}, "
          f"{engine.mode(spx)['label']}, stop loss "
          + (f"{spx['SPX_STOP_LOSS_PCT'] * 100:g}% of {spx['SPX_STOP_LOSS_BASIS'].replace('_', ' ')}"
             if spx["SPX_STOP_LOSS_ENABLED"] else "off")
          + f" - manage it at {url}/strategy", flush=True)
    mom = momentum_settings.load()
    print(f"Momentum scaling strategy: {'automatic' if mom['MOM_ENGINE_ENABLED'] else 'manual (automatic trading off)'}, "
          f"{momentum.mode(mom)['label']}, {'/'.join(momentum_settings.symbols(mom))}, daily limits "
          f"-${mom['MOM_DAILY_MAX_LOSS']:,.0f} / +${mom['MOM_DAILY_MAX_PROFIT']:,.0f} - manage it at {url}/momentum",
          flush=True)
    bst = builder_config.build_strategy(builder_config.load())
    print(f"Strategy Builder: {bst['strategy_label']} on {bst['timeframe']} candles, {'/'.join(bst['tickers'])}, "
          f"{'auto' if bst['trading_mode']['enable_auto_trading'] else 'manual (auto trading off)'}, "
          f"{builder.mode(bst)['label']} - manage it at {url}/builder", flush=True)
    tradebot_db.init(wait=5)
    tradebot_db.set_mode_provider(lambda: engine.mode(spx_settings.load()))
    tradebot_db.start_run(trader, spx)
    tradebot_db.flush(2)  # so the line below counts only writes that are really waiting
    print(tradebot_db.status_line(), flush=True)
    engine.start()
    momentum.start()
    if not builder.start():
        print("Strategy Builder: NOT started - another process is already running it.", flush=True)
    watcher = CommandWatcher(control)
    watcher.start()
    slack_listener = SlackCommandListener(control)
    print(f"Slack commands: {slack_listener.start()}", flush=True)
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        watcher.stop()
        engine.stop()
        momentum.stop()
        builder.stop()
        slack_listener.stop()
        server.server_close()
        tradebot_db.end_run()
        tradebot_db.shutdown(5)  # unsaved writes stay in mysql_pending.jsonl for the next start
        flush_slack(5)  # deliver anything still queued before the process exits


if __name__ == "__main__":
    main()
