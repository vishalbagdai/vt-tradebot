# Trading portal 2026

Local web portal for the options dashboard, the Tastytrade order ticket and the three strategies
(SPX iron condor, momentum scaling on SPY / QQQ / TQQQ, and the Strategy Builder). It is a Flask app with Jinja
templates. Every page shares one layout with a fixed top navigation bar.

```bash
pip install -r requirements.txt
python main.py                 # http://127.0.0.1:8765  (--port N, --host H, --no-browser)
python -m unittest discover -s tests -t .
```

Credentials and API keys are Windows environment variables read through `config.py`. Tastytrade settings live in
`.env`, which is generated on first run.

## Pages

| Nav button          | Route      | Template                    | Script / styles                          |
|---------------------|------------|-----------------------------|------------------------------------------|
| Options dashboard   | `/`        | `templates/dashboard.html`  | `static/js/dashboard.js`, `static/css/dashboard.css` |
| SPX condor strategy | `/strategy`| `templates/strategy.html`   | `static/js/strategy.js`, `static/css/strategy.css`   |
| Momentum strategy   | `/momentum`| `templates/momentum.html`   | `static/js/momentum.js`, `static/css/momentum.css`   |
| Strategy builder    | `/builder` | `templates/builder.html`    | `static/js/builder.js`, `static/css/builder.css`     |
| Framework           | `/framework` | `templates/framework.html` | `static/js/framework.js`, `static/css/framework.css` |
| API usage           | `/usage`   | `templates/usage.html`      | `static/js/usage.js`, `static/css/usage.css`         |

## Layout

```
main.py                     starts the server and the strategy engines (was options_dashboard.py)
config.py                   environment variables and strategy defaults (+ WEB_HOST / WEB_PORT)
app/
  __init__.py               create_app()
  paths.py                  PROJECT_ROOT - where .env, *.db, settings JSON and commands.json live
  runtime.py                shared objects: trader, trade controls, the 3 engines, the per-run trade token
  routes/
    common.py               JSON responses, trade-token / Host / Origin guard, POST body checks, error guards
    pages.py                the 5 pages + NAV_ITEMS (the top navigation bar)
    market.py               /api/report, /api/rsi, /api/presets, /api/usage-counts, /api/trade-control
    tasty.py                /api/tasty/*      order ticket
    spx.py                  /api/spx/*        SPX condor strategy
    momentum.py             /api/momentum/*   momentum strategy
    builder.py              /api/builder/*    Strategy Builder (delegates to strategy_builder/api.py)
    framework.py            /api/framework/*  Trading framework (delegates to framework/api.py) + report files
  services/                 trading logic, moved here unchanged
    spx_condor.py  spx_settings.py  spx_options_data.py
    momentum_scaling.py  momentum_settings.py
    tasty_trading.py  trade_control.py  notify_slack.py  slack_commands.py
    finnhub_rsi.py  twelvedata_ema.py  api_usage.py
    strategy_builder/       engine, rules, indicators, backtest, store, config, api.py
    framework/              trading framework: backtest / optimize / paper / live any configured strategy
configs/framework/          framework.yaml, strategies/*.yaml, examples/{backtest,paper,live}.yaml
  models/
    tradebot_db.py          MySQL trade database (schema migrations stay in sql/)
  templates/
    base.html               shared layout: <head>, trade-token <meta>, nav bar, content + scripts blocks
    partials/nav.html       the top navigation bar
    dashboard.html  strategy.html  momentum.html  builder.html  usage.html
  static/
    css/base.css            nav bar and layout shared by every page
    css/<page>.css          each page's own styles (moved out of the old HTML files, unchanged)
    js/<page>.js            each page's own script (moved out unchanged; reads the token from the <meta>)
    images/
scripts/import_sqlite_to_mysql.py
sql/                        MySQL migrations
tests/                      unit tests (test_web.py covers the routes and templates)
docs/
```

Runtime state stays in the project root, as it always has: `.env`, `commands.json`, `trade_control_state.json`,
`spx_condor.db`, `momentum_scaling.db`, `builder.db`, the `*_settings.json` files and `mysql_pending.jsonl`.
Every module resolves these paths through `app/paths.py`, so moving code never moves the data.

## Command-line tools

The tools now run as modules from the project root:

```bash
python -m app.services.trade_control stoptrade        # or status, resumetrade, pausetrade_30m, ...
python -m app.services.spx_condor scan
python -m app.services.momentum_scaling backtest --days 5
python -m app.services.spx_options_data --symbol SPX --json
python -m app.services.notify_slack "hello"
python -m app.models.tradebot_db status
python -m scripts.import_sqlite_to_mysql
python -m app.services.framework list                       # trading framework: strategies in the config
python -m app.services.framework backtest ema_pullback_short --days 59
python -m app.services.framework optimize ema_pullback_short --method walk_forward
python -m app.services.framework run --mode paper           # headless paper trading
```

## Trading framework

A config-driven framework for backtesting, optimizing, paper trading and live trading any strategy, built on the
portal's existing Tastytrade client, Yahoo feeds, trade controls, Slack and MySQL. Strategies, filters, entries,
exits, risk and the backtest / paper / live mode all come from `configs/framework/*.yaml`. The dashboard page is
`/framework`. See [app/services/framework/README.md](app/services/framework/README.md),
[docs/framework/ARCHITECTURE.md](docs/framework/ARCHITECTURE.md) and
[docs/framework/DEPLOYMENT.md](docs/framework/DEPLOYMENT.md).

## Adding a page

1. Business logic goes in `app/services/` (or `app/models/` for database code). Import it as
   `from app.services import my_module`.
2. Add the template `app/templates/my_page.html`:
   ```jinja
   {% extends "base.html" %}
   {% block title %}My Page{% endblock %}
   {% block styles %}<link rel="stylesheet" href="{{ url_for('static', filename='css/my_page.css') }}">{% endblock %}
   {% block content %}<div class="wrap">…</div>{% endblock %}
   {% block scripts %}<script src="{{ url_for('static', filename='js/my_page.js') }}"></script>{% endblock %}
   ```
   Define the page's colour tokens (`--page`, `--surface`, `--surface-2`, `--ink`, `--ink-2`, `--border`,
   `--accent`, `--accent-wash`) in its CSS like the other pages, so the nav bar follows its theme.
3. Add the route in `app/routes/pages.py`, and add a line to `NAV_ITEMS` for its nav button:
   ```python
   @bp.get("/my-page")
   def my_page():
       return render_template("my_page.html")
   ```
4. For JSON endpoints, add a blueprint in `app/routes/` and register it in `app/routes/__init__.py`.
   For trading endpoints, put them under one of the `TOKEN_PREFIXES` in `routes/common.py`, or add a new prefix
   there. Their page then sends the token as `X-Trade-Token`:
   ```js
   const TRADE_TOKEN = document.querySelector('meta[name="trade-token"]').content;
   ```
   POST handlers read the already-validated JSON body from `flask.g.body`.
