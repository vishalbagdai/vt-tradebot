# Injection demo: a host project using both components

A small, standalone "portal" that injects [market_feeds](../../packages/market_feeds/) and
[tasty_connect](../../packages/tasty_connect/) and adds its own rules on top. It runs without credentials:
it uses paper trading, Yahoo data when online and synthetic demo data otherwise.

```
samples/injection_demo/
  config/portal.yaml              all settings, no secrets (keys come from environment variables)
  sample_portal/
    composition.py                the composition root: builds and wires everything (read this first)
    host_hooks.py                 this project's logic: UsageCounter, RiskGate, AuditLog, ApiKeyGuard
    tastytrade_quotes.py          optional bridge: Tastytrade quotes as a market_feeds provider
    wsgi_host.py                  host #1: standard library only (no web framework)
    flask_host.py                 host #2: the same portal on Flask blueprints
    script_usage.py               no server: the components used from a plain script
  portal/index.html               the portal's own page: its own widget + both component pages embedded
  tests/test_sample_portal.py     end-to-end tests of the wiring (offline)
```

## Run

```bash
cd samples/injection_demo
python -m venv .venv && .venv\Scripts\activate        # Windows  (source .venv/bin/activate elsewhere)
pip install -r requirements.txt
python -m sample_portal.wsgi_host                     # or: python -m sample_portal.flask_host
```

Open http://127.0.0.1:8790. The access key for write calls is printed at startup. Set `SAMPLE_PORTAL_KEY` to fix it.

If PyYAML and requests are already installed, you can skip the install step: `sample_portal/__init__.py` falls back to the
package sources in this repository.

## How the wiring works

```python
usage = UsageCounter()                                   # host services
audit = AuditLog(Path("logs/orders.jsonl"))
guard = ApiKeyGuard(access_key)

hub = MarketDataHub(FeedSettings.from_dict(cfg["feeds"]),
                    hooks=FeedHooks(on_request=usage))                      # market_feeds gets the usage hook

broker = TastyBroker(broker_settings(cfg["broker"]),
                     quotes=hub,                                            # paper fills use the hub's quotes
                     hooks=BrokerHooks(before_order=RiskGate(hub, **cfg["risk"]),
                                       after_order=audit.after_order, on_fill=audit.on_fill,
                                       on_request=usage))                   # same usage hook, both components

feeds_api  = MarketDataApi(hub, guard=guard)            # mounted at /api/data
broker_api = BrokerApi(broker, guard=guard)             # mounted at /api/broker
```

| URL | Served by |
|---|---|
| `/` | the portal's own page |
| `/api/data/*`, `/api/data/ui` | market_feeds (JSON API + its page) |
| `/api/broker/*`, `/api/broker/ui` | tasty_connect (JSON API + its page) |
| `/api/host/usage`, `/api/host/audit` | the portal's own endpoints, fed by the hooks |

Things to try on the page:

- **Quick buy SPY**: fills in paper mode at the hub's price, and appears in the audit log.
- **Buy GME**: blocked by the portal's `RiskGate` (HTTP 423). The component didn't decide that, the host did.
- **Buy 100 SPY**: blocked by the `max_order_notional` rule.
- **Disable `yahoo` on the market_feeds page**: quotes fall back to `demo` straight away.
- **Switch mode to `dry_run`**: only possible with `TASTY_*` credentials. Orders are then validated by Tastytrade, never sent.

## Using real data or Tastytrade

- **Twelve Data / Finnhub**: set `TWELVEDATA_API_KEY` / `FINNHUB_API_KEY`, then enable the provider in `config/portal.yaml`
  or on the page.
- **Tastytrade**: set `TASTY_CLIENT_ID`, `TASTY_CLIENT_SECRET` and `TASTY_REFRESH_TOKEN`. This makes `dry_run` available. Set
  `use_tastytrade_quotes: true` to also use Tastytrade as the first quote provider.
- **Live orders** need `allow_live: true` (or `TASTY_ALLOW_LIVE=true`) **and** switching the mode to live with the `LIVE`
  confirmation. Keep `allow_live: false` unless you mean it.

## Security notes

This is a local demo. The access key is embedded in the page that this server serves, which is the same model the trading
portal uses for its trade token. Cross-site writes are refused by the `Origin` check, and the server binds to `127.0.0.1`.
Before exposing a host to a network, replace `ApiKeyGuard` with real authentication.

## Tests

```bash
python -m unittest discover -s tests -v
```
