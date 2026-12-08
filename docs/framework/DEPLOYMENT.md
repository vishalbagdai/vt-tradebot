# Trading framework: deployment

## Environment variables and secrets

Secrets are never written into the YAML configs. The framework resolves `${NAME}` (or `${NAME:-default}`) from
the process environment first, then from the portal's `.env` file.

| Variable | Used by | Notes |
|---|---|---|
| `TASTY_CLIENT_ID`, `TASTY_CLIENT_SECRET`, `TASTY_REFRESH_TOKEN` | broker, quotes | required by `config.py` |
| `TASTY_ACCOUNT`, `TASTY_ENV`, `DRY_RUN` | broker | `.env`. `DRY_RUN=false` is one of the three locks on live trading |
| `FINNHUB_API_KEY`, `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_ALLOWED_USERS` | portal | required by `config.py` |
| `SLACK_WEBHOOK` | Slack notifications | blank = Slack off |
| `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_USER`, `MYSQL_PASSWORD`, `MYSQL_DATABASE` | MySQL mirror | blank `MYSQL_USER` = recording off |
| `SMTP_*`, `DISCORD_WEBHOOK_URL`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | framework notifications | referenced from `framework.yaml` |

Rules:

- **Windows (local).** Use `setx NAME value`, then open a new terminal.
- **Linux.** Put the variables in `deploy/portal.env` (`chmod 600`, owned by the service user), loaded by
  systemd or docker compose.
- **Cloud.** Prefer the provider's secret store (e.g. Docker secrets or a cloud secret manager injecting env
  vars). Never commit `.env` or `deploy/portal.env`: both are git-ignored.

## Local (Windows or macOS)

```bash
pip install -r requirements.txt
python main.py                                    # portal: http://127.0.0.1:8765/framework
python -m app.services.framework validate         # check every config file
python -m app.services.framework backtest ema_pullback_short --days 59
```

## Example setups

### Backtest

```bash
python -m app.services.framework --config configs/framework/examples/backtest.yaml \
       backtest ema_pullback_short ema_crossover --days 59
```

Reports are written to `reports/<name>_backtest_<time>/`: `report.html`, `report.xlsx`, `trades.csv`, `equity.csv`,
`daily.csv`, `metrics.csv` and `result.json`. For tick or second data, put `data/SPY_tick.csv` (`time,price,size`)
or `data/SPY_5s.csv` (`time,open,high,low,close,volume`) in place, set the strategy's `timeframe` (`tick`, `5s`,
`1m`, ...) and pass `--provider csv`.

### Optimization

```bash
python -m app.services.framework optimize ema_pullback_short                         # method from the config
python -m app.services.framework optimize ema_pullback_short --method walk_forward
```

### Paper trading

```bash
python -m app.services.framework --config configs/framework/examples/paper.yaml run
```

Alternatively, set `framework.autostart: true` and start the portal, or press **Start enabled** on `/framework`.

### Live trading checklist

1. Run the strategy in paper mode for a meaningful period and compare its fills with the backtest.
2. Set `TASTY_ENV=cert` first (Tastytrade sandbox) with `DRY_RUN=false`, and run `--mode live` there.
3. For production, set all three locks:
   - `TASTY_ENV=live` and `DRY_RUN=false` in `.env`
   - `mode: live` in the strategy or framework file (or `--mode live`)
   - `framework.live_confirm: "I UNDERSTAND"`
4. Start small: `risk.max_qty`, `live_safety.max_order_value`, and low `account.*` limits
   (`configs/framework/examples/live.yaml` is a conservative starting point).
5. Know your three stop buttons:
   - **Emergency stop** on `/framework` flattens and blocks all framework trading.
   - `python -m app.services.trade_control stoptrade` (or typing `stoptrade` in Slack) blocks new entries
     portal-wide.
   - Ctrl+C or `systemctl stop` stops the process. Protective stops are monitored by the process, not resting at
     the broker, so do not leave live positions unattended with the process down.

```bash
python -m app.services.framework --config configs/framework/examples/live.yaml run
```

## Docker / docker compose

```bash
cp deploy/portal.env.example deploy/portal.env      # fill in
echo "MYSQL_PASSWORD=..." >> .env                   # compose reads these two for the mysql service
echo "MYSQL_ROOT_PASSWORD=..." >> .env
docker compose up -d --build                        # portal + MySQL
docker compose logs -f portal
docker compose --profile headless up -d framework   # optional: framework without the web portal
```

- **State.** Runtime state lives in the `portal-state` volume. The entrypoint links every state file and the
  `logs/`, `reports/` and `data/` folders into it, so rebuilding the image never loses positions, trade logs or
  settings.
- **Configs.** `./configs` is mounted read-only. Edit them on the host, then press **Reload config** on
  `/framework`.
- **Network.** The dashboard is published on `127.0.0.1:8765` only. It has no login of its own; its protection is
  the per-run token plus the Host/Origin check, which only accepts `127.0.0.1` / `localhost`.

## Linux server (systemd, no Docker)

```bash
sudo useradd --system --create-home trader
sudo mkdir -p /opt/trading-portal && sudo chown trader: /opt/trading-portal
sudo -u trader git clone <repo> /opt/trading-portal
cd /opt/trading-portal
sudo -u trader python3.12 -m venv .venv
sudo -u trader .venv/bin/pip install -r requirements.txt
sudo -u trader cp deploy/portal.env.example deploy/portal.env && sudo chmod 600 deploy/portal.env   # fill in
sudo cp deploy/trading-portal.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now trading-portal
journalctl -u trading-portal -f
```

MySQL: install `mysql-server` (8.x), create a database user with the privileges listed in `.env.example`, and set
`MYSQL_*` in `deploy/portal.env`. Migrations (including `sql/005_framework.sql`) run automatically at start.

## Cloud VPS

1. **Size.** 1 vCPU / 1-2 GB RAM is enough for the portal and a few strategies. Optimizations are CPU bound; use
   `optimization.workers` on bigger machines. Pick a region close to the broker (US East for Tastytrade).
2. **Harden.**
   - `ufw default deny incoming && ufw allow OpenSSH && ufw enable`
   - SSH keys only (`PasswordAuthentication no`)
   - unattended security upgrades
   - `timedatectl set-ntp true` (correct time matters for bar freshness and sessions)
3. **Install.** Follow either the Docker or the systemd section above.
4. **Reach the dashboard through an SSH tunnel.** Never open port 8765:
   ```bash
   ssh -N -L 8765:127.0.0.1:8765 trader@your-vps
   # then browse http://127.0.0.1:8765/framework on your own machine
   ```
   A public reverse proxy will not work as-is: the Host check rejects any host other than 127.0.0.1 / localhost,
   and that is deliberate. If remote access is required, put an authenticating VPN (WireGuard / Tailscale) in
   front rather than relaxing the check.
5. **Monitor.**
   - `logs/framework.jsonl` holds structured events; ship it with your log agent.
   - Configure Slack, Telegram or email for `error`, `risk` and `trade` events.
   - The Docker `HEALTHCHECK` (or `systemctl status`) watches the process.
   - Use `v_fw_strategy_performance` in MySQL for dashboards.
6. **Back up.** Take daily copies of the state volume (or `/opt/trading-portal/*.db`, `.env` and settings) and a
   `mysqldump` of the database.

## CI/CD

`.github/workflows/ci.yml` runs on every push and pull request:

1. Installs `requirements.txt` and `requirements-dev.txt` on Ubuntu and Windows (Python 3.12).
2. Validates every bundled framework config.
3. Runs the whole unit test suite under coverage and **fails below 80%** coverage of `app/services/framework`.
4. Builds the Docker image and smoke-tests it (`validate` inside the container).

**Deploying.** On the VPS, pull and restart: `git pull && docker compose up -d --build`, or
`git pull && systemctl restart trading-portal`. Restarting is safe: open positions are restored from
`framework.db` and old bars are never traded. Restart outside market hours when live positions are open.
