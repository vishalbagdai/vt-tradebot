#!/usr/bin/env python3
"""
Trading portal: the local web dashboard for spx_options_data.py, with a Tastytrade order ticket and the
SPX condor, Momentum and Strategy Builder strategy pages.

Pages (each with the same top navigation bar, app/templates/partials/nav.html):
    /           Options dashboard - report refreshed on demand for any symbol, plus the order ticket
    /strategy   SPX condor strategy (app/services/spx_condor.py, settings in spx_settings.py)
    /momentum   Momentum strategy on SPY / QQQ / TQQQ shares (app/services/momentum_scaling.py)
    /builder    Strategy builder - momentum, day/swing, trend following, mean reversion or custom rules
    /framework  Trading framework - config-driven strategies: backtest, optimize, paper and live trading
    /usage      API usage - recorded provider requests

The JSON API is in app/routes/; /api/tasty/* previews, places and cancels limit orders through tasty_trading.py.
Trading endpoints only accept requests from the dashboard pages themselves: each server run embeds a random
token in the page, and calls must carry it plus a matching Origin/Host (app/routes/common.py).

Usage:  python main.py [--port 8765] [--no-browser]
Then open http://127.0.0.1:8765
Tastytrade credentials and settings live in ./.env (generated on first run) - see tasty_trading.py.

Trade controls (trade_control.py) are checked before every order: stop / pause / hold / safe-only mode,
changed by typing them in Slack (slack_commands.py), by writing commands.json, or with
`python -m app.services.trade_control <command>`. Every command is acknowledged on Slack once applied. Orders,
blocks, control changes and errors are posted to Slack (notify_slack.py) when SLACK_WEBHOOK is set.
Credentials and API keys are Windows environment variables read through config.py.

The three strategies run in the background while the dashboard is up.

Everything is also recorded in the MySQL trade database (app/models/tradebot_db.py): this run, strategy scans
and trades, every order sent from the ticket (including dry runs, previews, blocks and rejections), settings and
control changes. Set MYSQL_USER / MYSQL_PASSWORD in .env to turn it on. Recording never delays or blocks an order.
"""

import argparse
import sys
import threading
import webbrowser

try:
    import config
except RuntimeError as exc:  # a required Windows environment variable is missing
    sys.exit(f"{exc} Set it (e.g. setx NAME value), open a NEW terminal so it is picked up, and start again.")
from werkzeug.serving import ThreadedWSGIServer, WSGIRequestHandler

from app import create_app
from app.models import tradebot_db
from app.runtime import builder, control, engine, framework, momentum, trader
from app.services import momentum_settings, spx_settings
from app.services.notify_slack import flush as flush_slack
from app.services.notify_slack import identity, webhook_url
from app.services.slack_commands import SlackCommandListener
from app.services.strategy_builder import config as builder_config
from app.services.trade_control import COMMANDS_FILE, CommandWatcher


class DashboardServer(ThreadedWSGIServer):
    # On Windows SO_REUSEADDR lets a second process bind a port that is already in use, so a stale
    # dashboard could silently keep answering requests. Fail loudly instead.
    allow_reuse_address = sys.platform != "win32"


class RequestHandler(WSGIRequestHandler):
    server_version = "OptionsDashboard/1.0"

    def log_request(self, code="-", size="-"):
        self.log("info", '"%s" %s %s', self.requestline, str(code), str(size))

    def log(self, type, message, *args):
        sys.stderr.write(f"[http] {self.address_string()} {message % args}\n")


def main():
    p = argparse.ArgumentParser(description="Run the options-data web dashboard.")
    p.add_argument("--host", default=config.WEB_HOST)
    p.add_argument("--port", type=int, default=config.WEB_PORT)
    p.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = p.parse_args()

    try:
        server = DashboardServer(args.host, args.port, create_app(), handler=RequestHandler)
    except SystemExit:  # werkzeug has already printed the OS error
        sys.exit(f"Port {args.port} is already in use. Stop the other dashboard or use --port.")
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
          f" - send commands via {COMMANDS_FILE.name} or `python -m app.services.trade_control <command>`",
          flush=True)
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
    fw = framework.cfg
    if framework.load_error:
        print(f"Trading framework: configuration error - {framework.load_error}", flush=True)
    else:
        print(f"Trading framework: {len(fw['strategies'])} strateg{'y' if len(fw['strategies']) == 1 else 'ies'} "
              f"in {framework.config_path.name}, mode {fw['framework']['mode']}, "
              f"{'autostart' if fw['framework']['autostart'] else 'start them'} at {url}/framework", flush=True)
        if fw["framework"]["autostart"]:
            out = framework.start()
            print(f"Trading framework: started {', '.join(out['started']) or 'nothing'}"
                  + "".join(f"; {n}: {e}" for n, e in out["errors"].items()), flush=True)
    watcher = CommandWatcher(control)
    watcher.start()
    slack_listener = SlackCommandListener(control)
    print(f"Slack commands: {slack_listener.start()}", flush=True)
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()  # werkzeug returns from here on Ctrl+C
        print("\nStopping.")
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        watcher.stop()
        engine.stop()
        momentum.stop()
        builder.stop()
        framework.shutdown()
        slack_listener.stop()
        server.server_close()
        tradebot_db.end_run()
        tradebot_db.shutdown(5)  # unsaved writes stay in mysql_pending.jsonl for the next start
        flush_slack(5)  # deliver anything still queued before the process exits


if __name__ == "__main__":
    main()
