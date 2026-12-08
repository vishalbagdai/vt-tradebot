# Reusable components

Two independent Python packages that any project can install and inject. Neither one imports the trading portal,
a web framework or the other package.

| Package | What it does | Depends on |
|---|---|---|
| [market_feeds](market_feeds/) | Quotes, bars, history and indicators from several providers (Yahoo, Twelve Data, Finnhub, CSV files, synthetic demo data, or your own), with per-provider settings, a fallback chain, caching, rate limits, streaming and usage hooks | `requests` |
| [tasty_connect](tasty_connect/) | Tastytrade connection (OAuth / session, account pinning, re-login) with **paper**, **dry-run** and **live** trading behind one broker object, plus risk / audit / auth hooks | `requests` |

Each package ships three ways to use it:

1. **Python objects**: `MarketDataHub` and `TastyBroker`, for scripts, bots and strategy engines.
2. **A JSON API that needs no framework**: `MarketDataApi` and `BrokerApi`. Mount it as a WSGI app (`api.wsgi()`), as a Flask
   blueprint (`api.flask_blueprint()`), or call `api.handle(method, path, query, body, headers)` from any other framework.
3. **An embeddable page** at `<mount prefix>/ui`: provider settings and live quotes, or account, order ticket, orders and positions.
   Embed it with an iframe, or build your own UI on the JSON API.

See [samples/injection_demo](../samples/injection_demo/) for a complete host project that wires both, and **[INTEGRATION_GUIDE.md](INTEGRATION_GUIDE.md)** for the step-by-step guide to adding the components to another project.

## Install

```bash
pip install -e packages/market_feeds[yaml]     # [yaml] = YAML settings files, [flask] = blueprint adapter
pip install -e packages/tasty_connect
```

## Injection points

**market_feeds**: `MarketDataHub(settings, hooks=Hooks(...), session=...)`

| Hook | Called with | Typical use |
|---|---|---|
| `on_request` | `provider, request_name, ok, elapsed_ms` | API usage counters, metrics |
| `on_error` | `provider, operation, exc` | alerting |
| `on_settings_change` | `FeedSettings` | persist settings changed on the page |

Use `hub.register(provider)` to add your own `DataProvider` subclass at runtime.

**tasty_connect**: `TastyBroker(settings, quotes=..., hooks=Hooks(...), session=...)`

| Hook | Called with | Typical use |
|---|---|---|
| `before_order` | `ticket, payload, mode`. Return a reason string to **block** the order | risk limits, kill switch, trading hours |
| `after_order` | `event` dict (outcome: placed, validated, rejected, blocked or failed) | audit log, database, Slack |
| `on_fill` | `order, mode` (paper fills) | notifications |
| `on_auth_error` | `exc` | alerting |
| `on_request` | `provider, request_name, ok, elapsed_ms` | API usage counters |

`quotes=` is any object with `get_quote(symbol) -> {"price", "bid", "ask"}`. A `MarketDataHub` qualifies, and that is
the only place the two components meet.

**Both APIs**: `guard(request) -> None | "reason"` runs before every request. Write calls are refused when no guard is
configured, unless you pass `allow_unguarded_writes=True`.

## Safety defaults (tasty_connect)

- The default mode is `paper`. Nothing reaches Tastytrade.
- `live` needs `allow_live=True` **and** `set_mode("live", confirm="LIVE")`. The API's `PUT /mode` also needs `allow_mode_switch=True`.
- `POST /orders` needs `"confirm": true` in the body.
- `max_shares` / `max_contracts` caps apply in every mode.
- A `before_order` hook that raises **blocks** the order, so a broken risk check fails closed.

## Tests

```bash
cd packages/market_feeds && python -m unittest discover -s tests -v
cd packages/tasty_connect && python -m unittest discover -s tests -v
```
