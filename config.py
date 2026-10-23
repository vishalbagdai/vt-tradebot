import os


def get_env(name: str, required: bool = True, default: str = "") -> str:
    value = os.getenv(name, default)

    if required and not value:
        raise RuntimeError(
            f"Required Windows environment variable '{name}' is not set."
        )

    return value


# Tastytrade
TASTY_CLIENT_ID = get_env("TASTY_CLIENT_ID")
TASTY_CLIENT_SECRET = get_env("TASTY_CLIENT_SECRET")
TASTY_REFRESH_TOKEN = get_env("TASTY_REFRESH_TOKEN")

# Legacy session login
TASTY_USERNAME = get_env("TASTY_USERNAME", required=False)
TASTY_PASSWORD = get_env("TASTY_PASSWORD", required=False)

# Trading account
TASTY_ACCOUNT = get_env("TASTY_ACCOUNT", required=False)

# Market data
FINNHUB_API_KEY = get_env("FINNHUB_API_KEY")
TWELVEDATA_API_KEY = get_env(
    "TWELVEDATA_API_KEY",
    required=False
)

# Slack
SLACK_WEBHOOK = get_env(
    "SLACK_WEBHOOK",
    required=False
)

SLACK_BOT_TOKEN = get_env("SLACK_BOT_TOKEN")
SLACK_APP_TOKEN = get_env("SLACK_APP_TOKEN")

SLACK_ALLOWED_USERS = [
    user.strip()
    for user in get_env("SLACK_ALLOWED_USERS").split(",")
    if user.strip()
]

SLACK_COMMAND_CHANNEL = get_env(
    "SLACK_COMMAND_CHANNEL",
    required=False
)


# ---------------- Web portal (main.py) ----------------
# Where the dashboard listens; `python main.py --host ... --port ...` overrides these for one run.
WEB_HOST = "127.0.0.1"
WEB_PORT = 8765


# ---------------- SPX iron-condor strategy (spx_condor.py) ----------------
# Defaults for the automated SPX iron condor (ported from the TAPN "Mr SPX" strategy). Every value below
# can also be changed on the Strategy page (http://127.0.0.1:8765/strategy); changes made there are saved
# to spx_strategy_settings.json and override these defaults. Delete that file to return to these values.

# Engine
SPX_ENGINE_ENABLED = False  # True = scan and manage trades automatically while the dashboard runs
SPX_LIVE = False            # True = real orders (ALSO needs DRY_RUN=false in .env); False = paper trades only

# Stop loss (new - the original strategy had none)
SPX_STOP_LOSS_ENABLED = True
SPX_STOP_LOSS_PCT = 0.20            # close the condor once its open loss reaches this fraction of the basis below
SPX_STOP_LOSS_BASIS = "max_risk"    # "max_risk" = % of the most the trade can lose; "credit" = % of premium collected
SPX_STOP_LOSS_CONFIRM_CHECKS = 2    # consecutive checks the loss must stay past the stop (ignores one bad quote)

# Other exits
SPX_PROFIT_TARGET_PCT = 0.50  # close once this fraction of the premium is captured
SPX_TIME_EXIT_DTE = -1        # close when days-to-expiry drops to this number; -1 = hold to expiration

# Condor structure
SPX_SHORT_DELTA = 0.16        # sold strikes (~16% chance of finishing in the money)
SPX_LONG_DELTA = 0.08         # bought "insurance" strikes
SPX_MAX_LEG_SPREAD_PCT = 25.0  # skip if any leg's bid/ask spread is wider than this % of its mid

# Entry gates. VIX below SPX_VIX_LOW -> short-dated condor; above SPX_VIX_HIGH -> longer-dated; between -> no trade.
SPX_VIX_LOW = 15.0
SPX_VIX_HIGH = 25.0
SPX_VIX_ENTRY_GATE = 30.0     # no new trades above this VIX (market stress)
SPX_SHORT_DTE_MIN = 3
SPX_SHORT_DTE_MAX = 20
SPX_LONG_DTE_MIN = 20
SPX_LONG_DTE_MAX = 60
SPX_BOLLINGER_GATE_ENABLED = True
SPX_BOLLINGER_PERIOD = 20
SPX_BOLLINGER_PCTB_LOW = 0.20  # skip when SPX sits near the lower band...
SPX_BOLLINGER_PCTB_HIGH = 0.80  # ...or near the upper band

# Risk and sizing
SPX_RISK_PCT_PER_TRADE = 0.03  # max loss of one condor as a fraction of account net-liq
SPX_MAX_CONTRACTS = 1          # hard cap per trade (DASHBOARD_MAX_CONTRACTS in .env also caps real orders)
SPX_PAPER_CAPITAL = 50000.0    # account size used for sizing paper trades
SPX_MAX_DAILY_LOSS = 1000.0    # $ loss in one day (realized + open) that blocks new entries until reset

# Schedule (US/Eastern market hours, Mon-Fri)
SPX_SCAN_INTERVAL_MINUTES = 30  # how often to look for a new trade while flat
SPX_MONITOR_SECONDS = 30        # how often to check the open trade


# ---------------- Momentum scaling strategy (momentum_scaling.py) ----------------
# Tom Hougaard-style momentum pyramiding on SPY / QQQ / TQQQ shares: small test entry once momentum is visible,
# add bigger size only while the trade works, exit everything the moment momentum dies, and stop for the day at
# either daily limit. Every value can also be changed on the Momentum page (http://127.0.0.1:8765/momentum);
# changes are saved to momentum_strategy_settings.json on top of these defaults.

# Engine
MOM_ENGINE_ENABLED = False  # True = scan, scale and exit automatically while the dashboard runs
MOM_LIVE = False            # True = real orders (ALSO needs DRY_RUN=false in .env); False = paper trades only

# Markets
MOM_TRADE_SPY = True
MOM_TRADE_QQQ = True
MOM_TRADE_TQQQ = True
MOM_DIRECTION = "long_only"  # "long_only" or "both" (shorting needs a margin account)
MOM_MAX_OPEN_POSITIONS = 1   # SPY/QQQ/TQQQ move together, so one at a time by default

# Daily limits (realized + open P&L, reset at midnight US/Eastern)
MOM_DAILY_MAX_LOSS = 100.0    # at -$100 everything is closed and trading stops for the day
MOM_DAILY_MAX_PROFIT = 100.0  # at +$100 everything is closed and trading stops for the day
MOM_MAX_TRADES_PER_DAY = 10   # no new entries once this many trades were opened today (0 = no limit)
MOM_MAX_LOSING_TRADES_PER_DAY = 3  # no new entries after this many losing trades today (0 = no limit)

# Momentum signals (on closed candles)
MOM_CANDLE_INTERVAL = "1m"   # "1m", "2m" or "5m"
MOM_LOOKBACK_BARS = 20       # bars that define the range being broken out of, and the average candle size
MOM_ACCEL_MULT = 1.8         # acceleration candle = range at least this many times the average range
MOM_MIN_BODY_PCT = 0.55      # signal candles need a body at least this share of their range
MOM_MIN_SIGNALS = 1          # how many of the four signals must agree before entering

# Entry and sizing
MOM_INITIAL_RISK_USD = 20.0  # the test position loses at most about this much if its stop is hit
MOM_STOP_ATR_MULT = 1.0      # initial stop = beyond the signal candle, at least this many average ranges away
MOM_MAX_POSITION_USD = 25000.0  # cap on one position's total value (all adds included)
MOM_MAX_SHARES = 500         # cap on one position's total shares

# Scaling (pyramiding)
MOM_MAX_ADDS = 3             # adds after the first entry
MOM_SCALE_MULT = 1.5         # each add is this many times the previous one (always strictly larger)
MOM_SCALE_STEP_ATR = 0.75    # price must have moved this many average ranges past the last fill to add
MOM_ADD_STOP_ATR = 0.5       # after an add, the whole position's stop moves to this many ranges behind the add

# Exits
MOM_FOLLOW_THROUGH_BARS = 3  # the test entry must gain half an average range within this many bars or it's cut
MOM_STALL_BARS = 4           # exit when no new high (low for shorts) in this many bars
MOM_FLATTEN_MINUTES = 5      # close everything this many minutes before the 16:00 ET close

# Schedule
MOM_MONITOR_SECONDS = 5      # how often open positions are checked against their stop and the daily limits
