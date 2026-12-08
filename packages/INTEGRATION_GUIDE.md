# Integration guide: market_feeds and tasty_connect

This guide shows how to add the two reusable components to **any** Python project, step by step:

| Component | Gives your project |
|---|---|
| **market_feeds** | Quotes, bars, history and indicators from Yahoo, Twelve Data, Finnhub, CSV files, synthetic demo data or your own provider. Each provider has its own settings, and the providers form a fallback chain with caching and rate limits. |
| **tasty_connect** | A Tastytrade connection with **paper**, **dry-run** and **live** trading behind one broker object, with the same order validation in every mode. |

Each component offers three layers, and you can stop at whichever one you need:

1. **Python objects** (`MarketDataHub`, `TastyBroker`): for scripts, bots, backtests and services.
2. **A JSON API** (`MarketDataApi`, `BrokerApi`): works with Flask, FastAPI or Django, or with no framework at all.
3. **Embeddable web pages** (`<prefix>/ui`): settings and live quotes, or account and order ticket.

Working references: `quant-lab` (a Flask dashboard) and `trial2/samples/injection_demo` (a standard-library WSGI host, a
Flask host and a plain script).

---

## Contents

1. [How the pieces fit](#1-how-the-pieces-fit)
2. [Add the components to your project](#2-add-the-components-to-your-project)
3. [Quick start (10 lines)](#3-quick-start-10-lines)
4. [Configure](#4-configure)
5. [Build a composition root](#5-build-a-composition-root)
6. [Inject your logic with hooks](#6-inject-your-logic-with-hooks)
7. [Expose the JSON APIs](#7-expose-the-json-apis)
8. [Embed the web pages](#8-embed-the-web-pages)
9. [Background work and shutdown](#9-background-work-and-shutdown)
10. [Test your integration](#10-test-your-integration)
11. [Extend: custom providers and bridges](#11-extend-custom-providers-and-bridges)
12. [Reference: Python API](#12-reference-python-api)
13. [Reference: JSON API](#13-reference-json-api)
14. [Security and go-live checklists](#14-security-and-go-live-checklists)
15. [Troubleshooting](#15-troubleshooting)
16. [Keeping copies in sync](#16-keeping-copies-in-sync)

---

## 1. How the pieces fit

```
                         YOUR PROJECT (host)
 ┌────────────────────────────────────────────────────────────────────┐
 │  composition root  (one function that builds and wires everything) │
 │                                                                    │
 │   your hooks:  usage counter · risk rules · audit log · auth guard │
 │        │                 │                │              │         │
 │        ▼                 ▼                ▼              ▼         │
 │  ┌───────────────┐  quotes=hub   ┌────────────────┐               │
 │  │ MarketDataHub │──────────────▶│  TastyBroker   │               │
 │  │ (market_feeds)│  get_quote()  │ (tasty_connect)│               │
 │  └──────┬────────┘               └──────┬─────────┘               │
 │         │                               │                          │
 │  MarketDataApi(hub, guard)       BrokerApi(broker, guard)          │
 │         │  mount at /api/data           │  mount at /api/broker    │
 └─────────┼───────────────────────────────┼──────────────────────────┘
           ▼                               ▼
  Yahoo / Twelve Data / Finnhub /     Tastytrade REST API
  CSV / demo / your provider          (or local paper fills)
```

Rules that keep the components reusable:

- **Neither component imports your project, a web framework or the other component.** They only meet where you pass
  the hub as the broker's `quotes=`. Any object with `get_quote(symbol)` works there.
- **Everything project-specific comes in through constructor arguments**: settings, hooks, an HTTP session and a guard.
- **You build them in one place** (the composition root) and pass them to whatever needs them. Don't create them as
  module-level globals.

---

## 2. Add the components to your project

Requirements: Python 3.10 or newer. `requests` is the only required dependency. The extras are `[yaml]` for YAML settings
files and `[flask]` for the blueprint adapter. On Windows, `tzdata` is installed automatically.

Choose one way to bring them in.

### Option A: copy them into your repo (self-contained)

```powershell
# from your project root
mkdir components
Copy-Item -Recurse ..\quant-lab\components\market_feeds  components\
Copy-Item -Recurse ..\quant-lab\components\tasty_connect components\
Get-ChildItem components -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
```

`requirements.txt`:
```
-e ./components/market_feeds[yaml]
-e ./components/tasty_connect
```
Record where and when you copied them (see [section 16](#16-keeping-copies-in-sync)).

### Option B: install from a path on disk (shared working copy)

```
-e ../quant-lab/components/market_feeds[yaml]
-e ../quant-lab/components/tasty_connect
```
Fixes made in the source folder take effect immediately. The folder has to exist on every machine that installs the project.

### Option C: install from a git repository

Once the components are pushed to a repository you can read:
```
market-feeds[yaml] @ git+https://github.com/<you>/<repo>.git@<tag>#subdirectory=components/market_feeds
tasty-connect @ git+https://github.com/<you>/<repo>.git@<tag>#subdirectory=components/tasty_connect
```
Pin a tag or commit so builds are reproducible.

### Install and check

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -c "import market_feeds, tasty_connect; print(market_feeds.__version__, tasty_connect.__version__)"
```

---

## 3. Quick start (10 lines)

This needs no credentials and no network: it uses synthetic data and paper trading.

```python
from market_feeds import FeedSettings, MarketDataHub
from tasty_connect import TastyBroker, TastySettings

hub = MarketDataHub(FeedSettings.from_dict({"providers": {"demo": {"type": "demo"}}}))
broker = TastyBroker(TastySettings(mode="paper"), quotes=hub)

print(hub.quote("SPY"))                                   # {"symbol", "price", "bid", "ask", "source", "ts"}
print(hub.bars("SPY", "5m", limit=3)["bars"])              # [{"t", "o", "h", "l", "c", "v"}, ...]
print(broker.place({"symbol": "SPY", "quantity": 5, "action": "Buy to Open"})["order"]["status"])  # Filled
print(broker.positions(), broker.account())
```

For real data, replace the settings with `FeedSettings.default()`, which tries demo first and Yahoo as the fallback, or
with your own provider list (next section).

---

## 4. Configure

### 4.1 market_feeds: `FeedSettings`

Build it with `FeedSettings.from_dict(dict)`, `FeedSettings.from_file("feeds.yaml" | "feeds.json")` or
`FeedSettings.default()`.

```yaml
providers:
  yahoo:      {type: yahoo, priority: 10, rate_limit_per_min: 60, quote_ttl: 3, bars_ttl: 60}
  twelvedata: {type: twelvedata, priority: 20, enabled: false, api_key_env: TWELVEDATA_API_KEY, rate_limit_per_min: 8}
  finnhub:    {type: finnhub, priority: 30, enabled: false, api_key_env: FINNHUB_API_KEY}
  files:      {type: csv, priority: 40, options: {path: data}}
  demo:       {type: demo, priority: 90}
stream:
  poll_seconds: 5
```

The key under `providers` is the provider's **name**, which you can choose. `type` selects the implementation.

| Field | Default | Meaning |
|---|---|---|
| `type` | required | `yahoo`, `twelvedata`, `finnhub`, `csv`, `demo`, or a type you registered |
| `enabled` | `true` | Disabled providers are skipped |
| `priority` | `100` | **Lower is tried first.** The hub falls through to the next provider on errors |
| `api_key` | `""` | Key given directly. Prefer `api_key_env` |
| `api_key_env` | `""` | Name of the environment variable that holds the key |
| `rate_limit_per_min` | `0` | `0` means unlimited. When the limit is reached the provider is skipped, not failed |
| `quote_ttl` | `2.0` | Seconds a quote is served from cache |
| `bars_ttl` | `30.0` | Seconds bars and history are served from cache |
| `timeout` | `15.0` | HTTP timeout in seconds |
| `options` | `{}` | Provider-specific: `csv` → `path`; `demo` → `base_price`, `spread` |

| Type | Quote | Bars | History | Key | Notes |
|---|:-:|:-:|:-:|:-:|---|
| `yahoo` | ✓ | ✓ | ✓ | no | Regular-hours candles. 4h and other multiples are resampled |
| `twelvedata` | ✓ | ✓ | ✓ | yes | The free plan allows 8 requests a minute, so set `rate_limit_per_min: 8` |
| `finnhub` | ✓ | | | yes | The free plan only offers quotes |
| `csv` | ✓ | ✓ | ✓ | no | Files named `<SYMBOL>_<timeframe>.csv`; a smaller timeframe is resampled |
| `demo` | ✓ | ✓ | ✓ | no | Deterministic synthetic prices, for tests and demos |

Timeframes are written as `<n>m`, `<n>h`, `<n>d` or `<n>w`, for example `1m`, `5m`, `1h`, `4h`, `1d` and `1w`.

Secrets: `to_dict()` and `save()` leave out `api_key` unless you pass `include_secrets=True`. `GET /providers` only
reports `api_key_set: true/false`.

### 4.2 tasty_connect: `TastySettings`

Build it with `TastySettings(...)`, `TastySettings.from_dict(dict)` or `TastySettings.from_env()`.

| Field | Env var (`from_env`) | Default | Meaning |
|---|---|---|---|
| `mode` | `TASTY_MODE` | `paper` | `paper`, `dry_run` or `live`. If unset, `DRY_RUN=true` gives `dry_run` and `DRY_RUN=false` gives `live` |
| `env` | `TASTY_ENV` | `live` | `live` (production) or `cert` (the Tastytrade sandbox) |
| `client_id`, `client_secret`, `refresh_token` | `TASTY_CLIENT_ID`, ... | `""` | OAuth (preferred) |
| `username`, `password` | `TASTY_USERNAME`, `TASTY_PASSWORD` | `""` | Legacy session login |
| `account` | `TASTY_ACCOUNT` | `""` | Pins an account number. If blank, the first margin account is used |
| `max_shares` | `TASTY_MAX_SHARES` | `100` | Hard cap per stock order, in **every** mode |
| `max_contracts` | `TASTY_MAX_CONTRACTS` | `1` | Hard cap per option leg, in every mode |
| `allow_live` | `TASTY_ALLOW_LIVE` | `false` | Must be true before live mode can be entered |
| `allow_mode_switch` | `TASTY_ALLOW_MODE_SWITCH` | `false` | Lets `PUT /mode` on the API change the mode |
| `paper_starting_cash` | ... | `100000` | Paper account cash |
| `paper_commission_per_contract` | ... | `1.0` | Paper commission per option contract |
| `paper_commission_per_share` | ... | `0.0` | Paper commission per share |
| `timeout` | `TASTY_TIMEOUT` | `30` | HTTP timeout in seconds |

**Precedence:** `from_env(**overrides)` applies keyword overrides **after** the environment, so overrides win. To make a
config file the defaults and let environment variables win, filter the file values first:

```python
def broker_settings(file_values: dict, environ=os.environ) -> TastySettings:
    defaults = {k: v for k, v in file_values.items() if not environ.get(f"TASTY_{k.upper()}")}
    return TastySettings.from_env(environ=environ, **defaults)
```

Credentials should only ever come from environment variables or a secret store, never from a committed file.
`settings.public()` returns everything except the secrets.

### 4.3 Which modes are available

| Mode | Needs | What happens to an order |
|---|---|---|
| `paper` | a quote source (`quotes=`), or credentials | Filled locally by `PaperAccount`. Nothing is sent |
| `dry_run` | credentials | Validated by Tastytrade (`/orders/dry-run`), with fees and buying-power effect. **Never sent** |
| `live` | credentials **and** `allow_live=True` **and** `set_mode("live", confirm="LIVE")` | Sent to Tastytrade |

`broker.preflight(mode)` lists what is missing for a mode, and `[]` means the mode is ready. `TastyBroker(...)` raises
`TradingDisabled` if the configured starting mode isn't available.

---

## 5. Build a composition root

Put all the wiring in **one function**. Everything else, such as routes, jobs and tests, receives the objects it builds.

```python
# myproject/container.py
import logging, os, secrets
from dataclasses import dataclass

from market_feeds import FeedSettings, MarketDataApi, MarketDataHub, Hooks as FeedHooks
from tasty_connect import BrokerApi, TastyBroker, TastySettings, Hooks as BrokerHooks

from myproject.hooks import AccessGuard, AuditLog, RiskGate, UsageCounter   # your code, see section 6

log = logging.getLogger("myproject")


@dataclass
class Services:
    hub: MarketDataHub
    broker: TastyBroker
    feeds_api: MarketDataApi
    broker_api: BrokerApi
    usage: UsageCounter
    audit: AuditLog


def build_services(cfg: dict, environ=os.environ, session=None) -> Services:
    usage = UsageCounter()
    audit = AuditLog("logs/orders.jsonl")
    guard = AccessGuard(environ.get("MYPROJECT_KEY") or secrets.token_urlsafe(18))

    hub = MarketDataHub(
        FeedSettings.from_dict(cfg["feeds"]),
        hooks=FeedHooks(on_request=usage,
                        on_error=lambda p, op, exc: log.warning("%s %s failed: %s", p, op, exc)),
        session=session)                                   # None = a real requests.Session

    broker = TastyBroker(
        broker_settings(cfg["broker"], environ),           # from section 4.2
        quotes=hub,                                        # paper fills use the hub's quotes
        hooks=BrokerHooks(before_order=RiskGate(hub, max_order_notional=25_000),
                          after_order=audit.after_order,
                          on_fill=audit.on_fill,
                          on_request=usage,
                          on_auth_error=lambda exc: log.error("Tastytrade login failed: %s", exc)),
        session=session)

    return Services(hub, broker, MarketDataApi(hub, guard=guard), BrokerApi(broker, guard=guard), usage, audit)
```

Tips:
- Accept `environ` and `session` as parameters. Tests then pass a dict and a fake session (see
  [section 10](#10-test-your-integration)).
- If you only need market data, leave out the broker, and the other way round. With no market data, the broker uses
  Tastytrade's own quotes for paper fills, provided credentials are set.

---

## 6. Inject your logic with hooks

Every hook is optional. Except for `before_order`, a hook that raises is logged and ignored, so your bookkeeping can never
break a data request or an order.

### 6.1 market_feeds hooks

```python
from market_feeds import Hooks
Hooks(on_request=..., on_error=..., on_settings_change=...)
```

| Hook | Signature | When | Typical use |
|---|---|---|---|
| `on_request` | `(provider, request_name, ok, elapsed_ms)` | Every outbound HTTP request | Usage counters, metrics, cost tracking |
| `on_error` | `(provider, operation, exc)` | A provider failed (the hub then tries the next one) | Alerts |
| `on_settings_change` | `(FeedSettings)` | A provider was changed through the API or `update_provider` | Persist the settings |

Example: save settings changed on the page, without keys:
```python
Hooks(on_settings_change=lambda s: s.save("config/feeds.json"))
```

### 6.2 tasty_connect hooks

```python
from tasty_connect import Hooks
Hooks(before_order=..., after_order=..., on_fill=..., on_auth_error=..., on_request=...)
```

| Hook | Signature | When | Notes |
|---|---|---|---|
| `before_order` | `(ticket, payload, mode) -> None or str` | Before every placement, in every mode | **Return a string to block** the order (`OrderBlocked`, HTTP 423). **If the hook raises, the order is blocked** (fail closed) |
| `after_order` | `(event)` | Every outcome | `event["outcome"]` is `placed`, `validated`, `rejected`, `blocked` or `failed` |
| `on_fill` | `(order, mode)` | A paper order filled | Live fills are reported by Tastytrade. Poll `get_order` or `orders()` |
| `on_auth_error` | `(exc)` | OAuth refresh or session login failed | Rate-limit your alerts yourself |
| `on_request` | `(provider, request_name, ok, elapsed_ms)` | Every Tastytrade HTTP request | Same signature as market_feeds, so one counter serves both |

`payload` is the validated Tastytrade order: `payload["legs"][i]` has `symbol`, `quantity`, `action` and
`instrument-type` (`Equity` or `Equity Option`). Use it rather than the raw `ticket`, because its fields are already
normalized.

The `after_order` event has these keys: `mode`, `source`, `ticket`, `payload`, `description`, `ts`, `outcome`, plus
`reason` (when blocked), `error` (when failed) or `result` (otherwise; same shape as `place()`'s return value).

Example: a risk gate:
```python
class RiskGate:
    def __init__(self, quotes, max_order_notional=25_000, blocked=("GME",)):
        self.quotes, self.max, self.blocked = quotes, max_order_notional, set(blocked)

    def __call__(self, ticket, payload, mode):
        leg = payload["legs"][0]
        if leg["symbol"].split()[0] in self.blocked:
            return f"{leg['symbol']} is blocked"
        if leg["instrument-type"] == "Equity":
            price = float(payload.get("price") or self.quotes.get_quote(leg["symbol"])["price"])
            if price * leg["quantity"] > self.max:
                return f"order value {price * leg['quantity']:,.0f} exceeds {self.max:,.0f}"
        return None   # allow
```

Example: an audit log:
```python
import json, time
class AuditLog:
    def __init__(self, path): self.path = path
    def after_order(self, e):
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": e["ts"], "mode": e["mode"], "outcome": e["outcome"],
                                 "what": e["description"], "reason": e.get("reason") or e.get("error")}) + "\n")
    def on_fill(self, order, mode):
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "mode": mode, "outcome": "filled", "id": order["id"]}) + "\n")
```

### 6.3 The guard (both JSON APIs)

```python
MarketDataApi(hub, guard=my_guard)      BrokerApi(broker, guard=my_guard)
```

`guard(request)` runs before **every** request. It receives a `Request` with these attributes:

| Attribute | |
|---|---|
| `method` | `"GET"`, `"POST"`, ... |
| `path` | Path inside the component, for example `/orders` |
| `query` | A dict of query parameters |
| `headers` | A dict with **lower-case** names. `req.header("X-API-Key")` is case-insensitive |
| `body` | The parsed JSON body, or `None` |
| `is_write` | `True` for POST, PUT, PATCH and DELETE |

Return `None` to allow the request, or a string to refuse it with **403** and that message.

**If no guard is given, every write request is refused**, unless you pass `allow_unguarded_writes=True` on purpose. Use that
only in tests or on a machine nobody else can reach.

Example: an access key plus a same-origin check:
```python
import hmac
class AccessGuard:
    def __init__(self, key): self.key = key
    def __call__(self, req):
        if not req.is_write:
            return None
        origin, host = req.header("origin"), req.header("host")
        if origin and host and origin.split("://", 1)[-1] != host:
            return "cross-origin write refused"
        if not hmac.compare_digest((req.header("x-api-key") or "").encode(), self.key.encode()):
            return "missing or wrong X-API-Key"
        return None
```
To use your existing login instead, check your session cookie or bearer token from `req.headers` in the guard.

---

## 7. Expose the JSON APIs

Choose the adapter that matches your stack. The prefix is up to you. Examples here use `/api/data` and `/api/broker`.

### 7.1 Flask

```python
app = Flask(__name__)
app.register_blueprint(services.feeds_api.flask_blueprint("market_feeds", url_prefix="/api/data"))
app.register_blueprint(services.broker_api.flask_blueprint("tasty_connect", url_prefix="/api/broker"))
```
Blueprint names must be unique within your app.

### 7.2 Any WSGI app (werkzeug, gunicorn, waitress, or the standard library)

`api.wsgi()` returns a plain WSGI app. Mount it so that the prefix is stripped from `PATH_INFO`:

```python
from werkzeug.middleware.dispatcher import DispatcherMiddleware
application = DispatcherMiddleware(your_main_wsgi_app, {
    "/api/data": services.feeds_api.wsgi(),
    "/api/broker": services.broker_api.wsgi(),
})
```
If you use the standard library without werkzeug, copy the small `Mounts` class from
`trial2/samples/injection_demo/sample_portal/wsgi_host.py`.

### 7.3 FastAPI or Starlette

```python
from a2wsgi import WSGIMiddleware          # pip install a2wsgi
app = FastAPI()
app.mount("/api/data", WSGIMiddleware(services.feeds_api.wsgi()))
app.mount("/api/broker", WSGIMiddleware(services.broker_api.wsgi()))
```
The WSGI calls are synchronous and run in a thread pool, which is fine for these request sizes.

### 7.4 Django (or anything else): call `handle()` directly

```python
# urls.py:  re_path(r"^api/broker/(?P<path>.*)$", broker_view)
import json
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt     # the component guard does the write check

@csrf_exempt
def broker_view(request, path):
    body = json.loads(request.body) if request.body else None
    resp = services.broker_api.handle(request.method, path, request.GET.dict(), body, dict(request.headers))
    return HttpResponse(resp.encoded(), status=resp.status, content_type=resp.content_type)
```
`handle(method, path, query, body, headers)` returns a `Response` with `status`, `body` and `content_type`, and
`encoded()` gives the bytes. It never raises: errors come back as JSON with a status code.

### 7.5 No HTTP at all

Use the Python objects directly: `services.hub.quote(...)` and `services.broker.place(...)`. The JSON API is optional.

### 7.6 Check that it works

```powershell
curl.exe http://127.0.0.1:8000/api/data/health
curl.exe http://127.0.0.1:8000/api/data/routes
curl.exe "http://127.0.0.1:8000/api/data/quote?symbol=SPY"
curl.exe http://127.0.0.1:8000/api/broker/status
curl.exe -X POST http://127.0.0.1:8000/api/broker/orders -H "Content-Type: application/json" -H "X-API-Key: <key>" `
  -d '{\"symbol\":\"SPY\",\"quantity\":1,\"action\":\"Buy to Open\",\"confirm\":true}'
```

---

## 8. Embed the web pages

Each component serves one self-contained page with no external scripts at `<prefix>/ui`. It finds its API from its own
URL, so it works under any prefix.

### 8.1 Iframe (simplest)

```html
<iframe src="/api/data/ui"   title="Market data" style="width:100%;height:760px;border:0"></iframe>
<iframe src="/api/broker/ui" title="Trading"     style="width:100%;height:760px;border:0"></iframe>
```

**Write calls from the pages** (saving provider settings, placing orders) send a key header:

- The header name is `X-API-Key` by default. Add `?auth_header=Your-Header` to the iframe URL to change it.
- The key is read from `sessionStorage`: **`mf-key`** for market_feeds and **`tc-key`** for tasty_connect. The user can
  also type it into the "Access key" field on the page.
- To avoid typing, have your page set both keys before the iframes load. They share session storage with your page
  because they're on the same origin:

```html
<script>
  const KEY = {{ access_key | tojson }};   // rendered by your server for a logged-in user only
  try { sessionStorage.setItem("mf-key", KEY); sessionStorage.setItem("tc-key", KEY); } catch (e) {}
</script>
```

Send `X-Frame-Options: SAMEORIGIN`, or a `frame-ancestors 'self'` CSP, on the component routes so other sites can't frame
the order ticket.

### 8.2 Build your own UI on the JSON API

All the data the pages show comes from the JSON API ([section 13](#13-reference-json-api)). Example widget:

```js
const q = await (await fetch("/api/data/quotes?symbols=SPY,QQQ")).json();          // reads: no key needed
const r = await fetch("/api/broker/orders", {method: "POST",
  headers: {"Content-Type": "application/json", "X-API-Key": KEY},
  body: JSON.stringify({symbol: "SPY", quantity: 1, action: "Buy to Open", confirm: true})});
```

---

## 9. Background work and shutdown

The components don't start threads unless you ask them to. Your project owns the schedule.

| Task | Call | Suggested schedule |
|---|---|---|
| Fill working paper orders (limit and stop) when price reaches them | `broker.sync()` | Every 2–10 seconds while in paper mode |
| Push new closed bars to your code | `hub.subscribe(symbol, tf, callback)` + `hub.start_stream()` | `stream.poll_seconds` in the settings |
| Shut down cleanly | `hub.close()` (stops the stream, closes sessions) | At exit |

```python
import threading
stop = threading.Event()
def paper_sync():
    while not stop.wait(5):
        try: services.broker.sync()
        except Exception: log.exception("paper sync failed")
threading.Thread(target=paper_sync, daemon=True).start()

def on_bar(symbol, timeframe, bars, last_price):     # bars = closed bars, oldest first
    ...
services.hub.subscribe("SPY", "5m", on_bar)
services.hub.start_stream()
# at exit: stop.set(); services.hub.close()
```

**The paper account lives in memory.** To keep it across restarts:
```python
state = services.broker.paper.snapshot()          # JSON-serializable dict; save it anywhere
services.broker.paper.restore(state)              # after startup
```

---

## 10. Test your integration

Make tests deterministic and offline:

```python
import copy, unittest
from myproject.container import build_services

def offline_cfg(cfg):
    cfg = copy.deepcopy(cfg)
    cfg["feeds"]["providers"] = {"demo": {"type": "demo"}}   # synthetic prices, no network
    cfg["broker"]["mode"] = "paper"
    return cfg

class IntegrationTests(unittest.TestCase):
    def setUp(self):
        # environ={} ignores real TASTY_* credentials on the developer's machine
        self.s = build_services(offline_cfg(load_config()), environ={"MYPROJECT_KEY": "k"})

    def test_paper_order_uses_hub_price(self):
        r = self.s.broker.place({"symbol": "SPY", "quantity": 1, "action": "Buy to Open"})
        self.assertEqual(r["order"]["legs"][0]["fills"][0]["price"], self.s.hub.quote("SPY")["ask"])

    def test_writes_need_the_key(self):
        resp = self.s.broker_api.handle("POST", "/orders",
                                        body={"symbol": "SPY", "quantity": 1, "action": "Buy to Open", "confirm": True})
        self.assertEqual(resp.status, 403)
```

More techniques:
- **Fake HTTP:** pass `session=` an object with `get(url, params=, headers=, timeout=)` for market_feeds, or
  `request(method, url, **kw)` for tasty_connect, that returns canned responses. The components' own tests show both
  (`FakeSession`, `FakeTasty`).
- **Fake quotes for the broker:** any object with `get_quote(symbol) -> {"price", "bid", "ask"}`.
- **Test through HTTP:** use Flask's `app.test_client()`, or call `api.handle(...)` directly. No server is needed.
- Run the components' own tests in your CI too:
  `cd components/market_feeds && python -m unittest discover -s tests`, and the same for `components/tasty_connect`.

---

## 11. Extend: custom providers and bridges

### 11.1 A new data provider

```python
from market_feeds import DataProvider, DataError, register_provider

@register_provider                                 # makes `type: polygon` usable in settings files
class PolygonProvider(DataProvider):
    type_name = "polygon"
    capabilities = frozenset({"quote", "bars"})    # any of: quote, bars, history

    def get_quote(self, symbol):
        data = self.http.get_json("https://api.example.com/quote", "GET /quote",   # rate limit + on_request hook
                                  params={"symbol": symbol},
                                  headers={"Authorization": f"Bearer {self.settings.resolved_key()}"})
        if "price" not in data:
            raise DataError(f"no price for {symbol}")   # the hub records it and falls through to the next provider
        return {"symbol": symbol, "price": float(data["price"]), "bid": None, "ask": None, "ts": data.get("ts")}

    def get_bars(self, symbol, timeframe, limit=200):
        ...  # return closed bars, oldest first: [{"t", "o", "h", "l", "c", "v"}]
```

- Import the module **before** building the hub, so the decorator has run.
- Raise `ProviderUnavailable` for "not right now" cases such as a missing key or no support for a timeframe. The hub skips
  the provider without counting a failure. Raise `DataError` for real failures.
- `self.http.get_json(...)` applies the provider's rate limit and timeout, and reports to `on_request`.

### 11.2 Register an instance you built yourself

```python
hub.register(MyProvider(ProviderSettings(name="mine", type="mine", priority=5), HttpClient("mine", Hooks())))
```

### 11.3 Bridge the two components (in your project, not inside them)

To use Tastytrade's quotes as a market data provider, put an adapter in **your** code:

```python
from market_feeds import DataProvider, Hooks, HttpClient, ProviderSettings

class TastytradeQuotes(DataProvider):
    type_name, capabilities = "tastytrade", frozenset({"quote"})
    def __init__(self, client, priority=5):
        super().__init__(ProviderSettings(name="tastytrade", type="tastytrade", priority=priority, quote_ttl=1),
                         HttpClient("tastytrade", Hooks()))
        self.client = client
    def get_quote(self, symbol):
        return {**self.client.get_quote(symbol), "source": self.name}

if broker.client is not None:          # credentials are configured
    hub.register(TastytradeQuotes(broker.client))
```

### 11.4 Your own analysis

The hub gives you plain lists of dicts. Write pure functions over them and call those from your services:
```python
closes = [b["c"] for b in hub.bars("SPY", "1d", limit=250)["bars"]]
from market_feeds.indicators import ema, rsi, sma          # local, no provider credits spent
```

---

## 12. Reference: Python API

### 12.1 `MarketDataHub(settings=None, hooks=None, session=None)`

| Method | Returns |
|---|---|
| `quote(symbol, provider=None)` (alias `get_quote`) | `{"symbol", "price", "bid", "ask", "source", "ts"}` |
| `quotes(symbols, provider=None)` | `{"quotes": {SYM: quote}, "errors": {sym: message}}` (never raises for a single bad symbol) |
| `bars(symbol, timeframe="5m", limit=200, provider=None)` | `{"symbol", "timeframe", "source", "bars": [...]}` |
| `history(symbol, timeframe="1d", days=30, provider=None)` | `{"symbol", "timeframe", "days", "source", "bars": [...]}` |
| `indicator(symbol, timeframe, kind, period=14, limit=200, provider=None)` | `{"indicator", "period", "values": [{"t", "value"}], ...}`. `kind` is `sma`, `ema` or `rsi` |
| `update_provider(name, patch)` | Changes `enabled`, `priority`, `rate_limit_per_min`, `quote_ttl`, `bars_ttl`, `timeout` or `api_key` at runtime |
| `status()` | Providers (keys masked) with health: `calls`, `failures`, `last_ok`, `last_error` |
| `register(provider)` / `provider(name)` | Adds or gets a provider instance |
| `subscribe(symbol, tf, cb)` / `unsubscribe(...)` / `start_stream()` / `stop_stream()` / `close()` | Streaming and shutdown |
| `MarketDataHub.from_file(path, **kw)` | Builds the hub from a settings file |

Passing `provider="name"` asks only that provider, with no fallback. Symbols are upper-cased and validated, and a bad
symbol raises `ValueError`.

Errors: `ValueError` (bad input), `ProviderUnavailable` (nothing enabled or capable; a subclass of `DataError`),
`DataError` (every provider tried has failed).

### 12.2 `TastyBroker(settings=None, hooks=None, quotes=None, client=None, session=None)`

| Method | Returns / does |
|---|---|
| `mode` | The current mode |
| `preflight(mode)` | A list of problems; `[]` means the mode is ready |
| `set_mode(mode, confirm=None)` | Switches mode. Live needs `confirm="LIVE"` and `allow_live`. Raises `TradingDisabled` otherwise |
| `status(fetch_account=True)` | Mode, availability of each mode, public settings, account (or `error`) |
| `account()` | `{"mode", "account", "cash", "net_liq", "buying_power", ...}` (paper adds `realized_pnl` and `commissions`) |
| `positions()` | `[{"symbol", "instrument_type", "quantity", "avg_price", "mark", "multiplier"}]` (short quantities are negative) |
| `orders()` | Paper: recent orders. Dry run and live: working Tastytrade orders |
| `get_order(id)` / `cancel(id)` | Order summary |
| `preview(ticket)` | Validates and estimates without placing: `{"ok", "errors", "warnings", "fees", "buying_power_change", ...}` |
| `place(ticket, source="api")` | Result (below). Raises `ValueError` (bad ticket), `OrderBlocked` (your hook), `TastyError` (Tastytrade 5xx) |
| `sync()` | Paper: fills working orders whose price has been reached. Returns the orders that finished |
| `reset_paper()` | Paper account back to its starting cash |
| `client` / `paper` | The underlying `TastyClient` (None without credentials) and `PaperAccount` |

**Ticket formats**

```python
# shares
{"symbol": "SPY", "quantity": 10, "action": "Buy to Open",          # Buy to Open | Sell to Open | Buy to Close | Sell to Close
 "order_type": "Market",                                            # Market | Limit | Stop | Stop Limit
 "price": 512.30,            # Limit / Stop Limit
 "stop_price": 505.00,       # Stop / Stop Limit
 "time_in_force": "Day"}     # Day | GTC

# options (1-4 legs, always a net limit order)
{"legs": [{"symbol": "SPY   261218C00600000", "action": "Buy to Open"},
          {"symbol": "SPY   261218C00610000", "action": "Sell to Open"}],
 "quantity": 1, "price": 2.50, "price_effect": "Debit", "time_in_force": "Day"}
```
Option symbols can be OCC (root padded to 6 characters) or written without padding (`SPY261218C00600000`).

**`place()` result (the same shape in every mode)**
```python
{"mode": "paper", "sent": False, "accepted": True, "description": "Buy to Open 10x SPY Market",
 "order": {"id", "status", "legs": [{"symbol", "action", "quantity", "remaining", "fills": [{"price", "quantity"}]}], ...},
 "errors": [], "warnings": [], "fees": None, "buying_power_change": None, "payload": {...}}
```
- `sent` is only `True` for a live order Tastytrade accepted.
- `accepted` is `False` when the order was rejected (insufficient paper cash, closing a position you don't hold,
  Tastytrade validation errors). In that case `errors` explains why.

**Paper fill rules:**
- Market buys fill at the ask and sells at the bid, falling back to the last price.
- Limit orders fill when the price is at the limit or better. Otherwise they rest until `sync()`.
- Stop orders trigger on the last price.
- Option legs use a ×100 multiplier.
- "to Close" actions must reduce an existing position.
- Buys need enough cash.
- A market order with no quote available is rejected.

---

## 13. Reference: JSON API

All responses are JSON unless noted. Errors look like `{"error": "message"}`.

### 13.1 market_feeds (mounted at e.g. `/api/data`)

| Method | Path | Notes |
|---|---|---|
| GET | `/health` | `{"ok": true}` |
| GET | `/routes` | All routes, machine readable |
| GET | `/providers` | Settings (keys masked) and health for every provider, plus stream status |
| PATCH | `/providers/{name}` | Body `{"enabled": false, "priority": 5, "api_key": "...", ...}`. **Write** |
| GET | `/quote?symbol=SPY[&provider=yahoo]` | |
| GET | `/quotes?symbols=SPY,QQQ[&provider=]` | Up to 50 symbols |
| GET | `/bars?symbol=SPY&timeframe=5m[&limit=200][&provider=]` | `limit` from 1 to 5000 |
| GET | `/history?symbol=SPY&timeframe=1d[&days=30][&provider=]` | `days` from 1 to 3650 |
| GET | `/indicator?symbol=SPY&timeframe=1d&kind=ema[&period=20][&limit=200]` | `kind`: `sma`, `ema` or `rsi` |
| GET | `/usage` | Per-provider calls and failures |
| GET | `/ui` | HTML page |

Status codes: 400 bad input · 403 guard refused · 404/405 unknown route · 502 provider error · 503 no provider available.

### 13.2 tasty_connect (mounted at e.g. `/api/broker`)

| Method | Path | Notes |
|---|---|---|
| GET | `/health` | `{"ok": true, "mode"}` |
| GET | `/routes` | |
| GET | `/status` | Mode, what each mode needs, limits, account |
| GET | `/account` | Balances for the current mode |
| GET | `/positions` | `{"mode", "positions": [...]}` |
| GET | `/orders` | `{"mode", "orders": [...]}` |
| GET | `/orders/{id}` | |
| POST | `/orders/preview` | Body: a ticket. **Write** (never places an order) |
| POST | `/orders` | Body: a ticket plus **`"confirm": true`**. Optional `X-Order-Source` header, recorded in the event. **Write** |
| DELETE | `/orders/{id}` | Cancel. **Write** |
| GET | `/mode` | `{"mode", "available": {...}, "switchable"}` |
| PUT | `/mode` | `{"mode": "dry_run"}`, or `{"mode": "live", "confirm": "LIVE"}`. Needs `allow_mode_switch`. **Write** |
| POST | `/paper/sync` | Fills paper orders whose price has been reached. **Write** |
| POST | `/paper/reset` | **Write** |
| GET | `/ui` | HTML page |

Status codes: 400 bad ticket or missing confirm · 403 guard refused or mode switching disabled · **423 blocked by your
`before_order` hook** · 502 Tastytrade error · 503 mode unavailable (for example, no credentials).

The request body is limited to 64 KB by default (`max_body=` in the API constructor).

---

## 14. Security and go-live checklists

### Before anyone else can reach your host

- [ ] Pass a real `guard` to **both** APIs. Never use `allow_unguarded_writes=True` outside tests.
- [ ] The guard checks your real authentication (session or token) and refuses cross-origin writes.
- [ ] Bind to `127.0.0.1` unless you have authentication and TLS in front.
- [ ] Send `X-Frame-Options: SAMEORIGIN` (or a `frame-ancestors` CSP) for `/ui` and your pages.
- [ ] Credentials come from environment variables or a secret store. `.env` is git-ignored, and settings files hold `api_key_env` names, not keys.
- [ ] If you embed the access key in a page, that page is served only to authenticated users.

### Before switching to live trading

- [ ] Run in `paper`, then in `dry_run`, with your real hooks and limits.
- [ ] `max_shares` and `max_contracts` are as low as your strategy allows.
- [ ] `before_order` enforces your limits: order value, symbols, trading hours, daily loss, kill switch.
- [ ] `after_order` records every outcome somewhere durable, and you've checked that records arrive.
- [ ] `on_auth_error` alerts someone.
- [ ] `TASTY_ACCOUNT` pins the intended account.
- [ ] To go live: set `allow_live=true`, then `set_mode("live", confirm="LIVE")`. Keep `allow_mode_switch=false` on the API if
  only operators should be able to switch.

---

## 15. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `ModuleNotFoundError: market_feeds` | Not installed in the active environment. Activate the venv and run `pip install -r requirements.txt` |
| `ZoneInfoNotFoundError` on Windows | Run `pip install tzdata` (normally pulled in automatically) |
| `403 write endpoints are disabled` | No `guard=` was given to the API. Pass one |
| `403 missing or wrong X-API-Key` on the embedded page | Set `sessionStorage` `mf-key` / `tc-key`, or type the key into the page's "Access key" field |
| `503 no enabled provider offers quote` | Every provider is disabled or lacks the capability. Check `GET /providers` |
| `502 ...` from market data | Every provider that was tried failed. The message lists each provider's error. Check `GET /providers` → `last_error` |
| A provider is always skipped | It's rate limited, or its API key is missing (`api_key_set: false`). Both count as "unavailable", not failed |
| `TradingDisabled: paper mode needs a quote source` | Pass `quotes=hub` (or set credentials) |
| `TradingDisabled: dry_run mode needs Tastytrade credentials` | Set the `TASTY_*` environment variables, and check the process can see them (open a **new** terminal after `setx`) |
| `423` on every order | Your `before_order` hook returned a reason, or it raised (fail closed; the error is logged) |
| Paper limit orders never fill | Call `broker.sync()` on a timer (section 9) |
| `ValueError: share quantity must be between 1 and 100` | Raise `max_shares` in the settings |
| Two copies of a component behave differently | See section 16 |

---

## 16. Keeping copies in sync

If you **copied** the components (option A), keep a record next to them, for example in `components/README.md`:

```
| Package | Copied from | Date | Source commit |
| market_feeds | quant-lab/components/market_feeds | 2026-11-26 | <hash> |
## Local changes since the copy
- 2026-12-02 market_feeds: added PolygonProvider (also needs to go upstream)
```

To compare a copy with its source:
```powershell
git diff --no-index ..\quant-lab\components\market_feeds components\market_feeds
```

When three or more projects use the components, move them into their own repository and switch every project to
option C. A fix then reaches every project through a version bump instead of copy-and-paste.
