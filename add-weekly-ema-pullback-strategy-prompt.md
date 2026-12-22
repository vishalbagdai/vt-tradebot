# Claude Code Prompt: Implement Weekly Trend / Daily Momentum Strategy in My Existing Python Trading Bot

## Objective
Implement a new automated trading strategy named:

**Weekly Trend with Daily Momentum – Weekly EMA Pullback and Daily Trailing Stop**

I already have an existing Python-based automated trading bot. I want this strategy integrated into the existing application as a **separate, independent strategy module**, following the architecture and coding conventions already used by the bot.

The implementation must support automated entries, position management, stop-loss updates, and exits.

## 1. First inspect my existing project
Before writing or modifying code:

1. Inspect the complete project structure.
2. Identify the existing strategy framework and how strategies are registered, started, stopped, and monitored.
3. Identify existing market-data providers, indicators, broker integration, order management, account management, database, scheduler, logging, and dashboard components.
4. Understand how paper trading and live trading are currently selected.
5. Identify how existing strategies calculate position sizes and manage open positions.
6. Review the existing database schema and configuration patterns.
**Important architecture requirements:**

- Do not rebuild the trading bot.
- Do not introduce a new architecture or framework unnecessarily.
- Do not replace existing shared services.
- Do not modify existing strategies unless absolutely necessary.
- Implement this strategy as an independent module using the existing framework.
- Reuse existing market data, indicators, broker, order execution, risk management, database, and logging services wherever possible.
- Make only the minimum shared-framework changes needed to register and operate this strategy.
- Follow existing naming conventions, coding standards, and dependency-injection patterns.
If an essential integration detail is unclear, explain what you found and ask before making a potentially disruptive architectural decision.

## 2. Create a separate strategy module
Strategy name: `WeeklyEmaPullbackStrategy`

Create a dedicated folder/module following the existing project conventions.

Suggested logical separation:

- Strategy main controller
- Strategy configuration
- Weekly trend detector
- EMA and RSI indicator calculations
- Pullback detector
- Hammer candle detector
- Entry signal manager
- Initial stop-loss manager
- Weekly trailing-stop manager
- Daily trailing-stop manager
- Position and exit manager
- Strategy-specific tests
These are logical responsibilities, not mandatory filenames. Adapt them to the existing project structure.

The new strategy must have independent:

- Configuration
- Enabled/disabled status
- Watchlist
- Account selection, using existing account-management functionality
- Open-position tracking
- Trade history
- Performance reporting
- Logs and error handling

## 3. Trading strategy rules
Implement the following rules in the specified order.

### A. Identify the weekly uptrend
Use the weekly timeframe.

Bullish trend requires all conditions:

1. Current completed weekly candle closes above the 100 EMA.
2. Current completed weekly candle closes above the 200 EMA.
3. 100 EMA is above the 200 EMA.
If any condition fails, do not generate a new bullish entry.

### B. Identify the weekly pullback
After confirming the uptrend:

1. Wait for price to pull back toward the weekly 100 EMA or 200 EMA.
2. Identify whether price is testing the EMA support area.
3. Confirm that the EMA support area is holding.
4. Weekly RSI must be below 35.
Do not enter simply because price is close to an EMA. Implement a configurable support-confirmation rule.

### C. Hammer candle confirmation
Identify a bullish Hammer candle on the weekly timeframe around the EMA support area.

Create configurable Hammer detection parameters, including:

- Minimum lower-wick-to-body ratio.
- Maximum upper-wick-to-body ratio.
- Minimum or maximum candle-body percentage.
- Whether the candle must close bullish.
- Whether the candle must form within a configurable distance of the EMA support zone.
Do not hardcode arbitrary thresholds without exposing them in configuration.

### D. Entry condition
Once the setup is confirmed:

- Record the Hammer candle's open, close, high, and low.
- Calculate the Hammer body high as the greater of its open and close.
- Set the buy-entry trigger above the Hammer body high.
- Enter only when market price crosses the configured trigger.
**Important:** The entry trigger is above the Hammer candle's BODY HIGH, not necessarily above its full candle high.

Example:

- Open: $100
- Close: $105
- Low: $92
- High: $108
- Body high: $105
- Entry trigger: above $105, plus any configured entry buffer.
Support both stop-entry and equivalent existing broker-supported order types, depending on the bot's current execution architecture.

Do not repeatedly submit duplicate entry orders for the same setup.

### E. Initial stop loss
After entry, calculate the initial stop loss using the strategy's configured method.

Supported methods:

1. Below the pullback swing low.
2. Below the candle that breaks the EMA support area.
Allow a configurable stop buffer.

The selected stop must be below the entry price. If the calculated stop is invalid, reject the trade and log the reason.

### F. Weekly trailing stop
Initially, manage the position using the weekly timeframe.

For every completed weekly candle:

- Read the previous completed weekly candle's low.
- Update the trailing stop to that low, subject to the existing stop-management rules.
- Never move the stop downward for a long position.
- Only tighten the stop.
Do not use an unfinished weekly candle's low as the confirmed weekly trailing-stop value.

### G. Switch to daily trailing stop
Continue monitoring the daily RSI.

When daily RSI crosses above 70, activate daily trailing-stop management.

For the first daily trailing-stop update:

- Use the previous completed daily candle's low.
- Continue updating the stop using the previous completed daily candle's low.
- Never lower an existing stop.
Once daily trailing mode is activated, it remains active for the rest of the position unless explicitly configured otherwise.

**Important:** The daily RSI activation must be configurable as either:

- RSI crosses from below 70 to above 70 on a completed daily candle; or
- RSI moves above 70 based on the existing intraday indicator implementation.
Default to completed daily candle confirmation for safer and more consistent behavior.

### H. Exit conditions
Exit the position when:

1. The active stop loss is triggered.
2. The broker reports that the stop order has filled.
3. An existing risk-management rule requires an emergency exit.
Use the existing order-management system for all exit orders.

Ensure that the strategy does not submit duplicate exit orders or leave orphaned protective orders.

## 4. Configurable strategy parameters
All strategy parameters must be configurable without changing source code.

Create a configuration structure compatible with the existing bot.

Include at least:

Parameter | Default

Weekly fast EMA | 100

Weekly slow EMA | 200

Weekly RSI period | 14

Weekly RSI threshold | 35

Daily RSI period | 14

Daily RSI trailing activation | 70

Entry trigger | Hammer body high

Initial stop method | Swing low

Stop buffer | Configurable

EMA support tolerance | Configurable

Hammer lower-wick/body ratio | Configurable

Hammer upper-wick/body ratio | Configurable

Maximum position risk | Configurable

Maximum open positions | Configurable

Maximum capital allocation | Configurable

Entry order type | Configurable

Trading mode | Existing paper/live selector
Do not assume these defaults are optimal. Make them editable and validate all values.

Also expose the RSI re-entry rule as a setting:

- `below_threshold`: RSI simply needs to be below 35.
- `cross_above_threshold`: RSI must first be below 35 and then cross back above 35 before entry.
Default to `below_threshold` unless the existing strategy framework has a standard convention.

Expose the EMA support confirmation method as a setting, including touch, close above, and reclaim after a temporary break.

## 5. Position sizing and risk management
Integrate with the bot's existing risk-management service.

Requirements:

- Calculate position size based on account equity and configured risk percentage.
- Use the distance between entry and initial stop loss.
- Respect available buying power.
- Respect maximum position size and capital allocation.
- Respect existing account-level and portfolio-level risk limits.
- Prevent duplicate exposure from multiple signals for the same symbol.
- Reject trades when the risk calculation is invalid.
Do not bypass any existing risk-management controls.

If the existing bot supports stocks, ETFs, and options, keep strategy signal generation separate from instrument selection and execution. Do not assume options contracts can use the same position-sizing calculation as shares.

## 6. Market data and indicator calculations
Use the existing market-data provider wherever possible.

Requirements:

- Weekly OHLCV candles.
- Daily OHLCV candles.
- Weekly 100 EMA.
- Weekly 200 EMA.
- Weekly RSI.
- Daily RSI.
- Accurate candle timestamps and market-session handling.
- Correct handling of holidays and shortened trading sessions.
- No look-ahead bias.
- Use completed candles for confirmed weekly/daily signals.
Avoid recalculating all historical indicators unnecessarily. Reuse cached data and existing indicator services where practical.

Validate indicator calculations against known reference values and ensure sufficient historical data exists before generating signals.

## 7. Automated execution and broker integration
Use the existing broker integration and order-management system.

Requirements:

- Submit buy orders when the entry condition is satisfied.
- Confirm broker acceptance and actual fill status.
- Track partially filled orders.
- Attach or maintain protective stop-loss orders using existing broker capabilities.
- Update trailing stops when the relevant completed candle is available.
- Cancel or replace existing stop orders safely.
- Handle rejected, cancelled, expired, and partially filled orders.
- Reconcile broker positions with internal strategy positions.
- Prevent duplicate orders after application restarts.
- Handle API errors, rate limits, and temporary connection failures.
Do not assume a broker order was filled just because an order request succeeded.

Maintain a consistent internal position state based on broker-confirmed order events.

## 8. Strategy lifecycle and scheduling
Integrate with the existing scheduler and strategy lifecycle.

The strategy should:

1. Load its configuration.
2. Load historical market data.
3. Calculate indicators.
4. Identify eligible weekly setups.
5. Monitor entry triggers.
6. Manage active positions.
7. Update weekly and daily trailing stops when appropriate.
8. Reconcile orders and positions.
9. Persist state and performance.
10. Recover safely after application restart.
Avoid unnecessary polling or repeated API calls.

The strategy must not accidentally generate multiple entries from the same weekly Hammer candle.

## 9. Database and persistence
Use the existing database and repository patterns.

Persist the following information using the existing schema where appropriate:

- Strategy configuration.
- Strategy enabled/disabled state.
- Symbol and timeframe.
- Weekly trend status.
- EMA values.
- RSI values.
- Pullback information.
- Hammer candle OHLC values.
- Entry trigger.
- Entry order ID and fill information.
- Initial stop loss.
- Current trailing stop.
- Active trailing mode: weekly or daily.
- Position quantity.
- Exit order ID and fill information.
- Realized and unrealized P&L.
- Trade status.
- Timestamps.
- Error and rejection details.
Use a strategy identifier so its records remain separate from other strategies.

Avoid unnecessary database migrations. If migrations are required, make them backward-compatible and follow the existing migration process.

## 10. Dashboard integration
Add the strategy to the existing dashboard using the current UI conventions.

I want to be able to:

- Enable or disable this strategy.
- Select its account.
- Select symbols/watchlist.
- Configure EMA and RSI settings.
- Configure Hammer parameters.
- Configure risk and position sizing.
- Select paper or live mode through the existing account/trading-mode controls.
- View current strategy status.
- View detected weekly setups.
- View pending entry orders.
- View open positions.
- View initial and current stop losses.
- See whether weekly or daily trailing mode is active.
- View completed trades.
- View P&L and performance statistics.
- View strategy-specific execution and error logs.
Do not redesign the entire dashboard. Add the minimum required screens, controls, and fields using the existing design system.

## 11. Backtesting and validation
Implement this strategy so it can be tested independently using the existing backtesting framework.

If no backtesting framework exists, propose a minimal compatible implementation before introducing a new subsystem.

Test:

1. Weekly uptrend identification.
2. EMA pullback detection.
3. EMA support confirmation.
4. Weekly RSI below 35.
5. Hammer detection.
6. Entry above Hammer body high.
7. Initial stop calculation.
8. Weekly trailing stop.
9. Daily RSI crossing above 70.
10. Switching from weekly to daily trailing.
11. Stop-loss execution.
12. Duplicate signal prevention.
13. Position sizing.
14. Broker order rejection.
15. Restart and position reconciliation.
Backtesting must avoid look-ahead bias and use realistic order-fill assumptions.

Include transaction costs and slippage where supported.

Generate useful performance metrics:

- Total trades.
- Win rate.
- Average winning trade.
- Average losing trade.
- Profit factor.
- Maximum drawdown.
- Net P&L.
- Average holding period.

## 12. Safety and operational requirements

- Paper trading must be the default for initial testing.
- Never enable live trading automatically.
- Respect the existing paper/live account isolation.
- Never expose API credentials in logs.
- Never hardcode account credentials.
- Never bypass existing risk controls.
- Make order execution idempotent.
- Add structured logging for every signal, order, stop update, and exit.
- Handle application crashes and restarts safely.
- Do not silently ignore execution failures.
- Ensure that stop updates cannot accidentally loosen protection.
- Provide clear error messages when data is insufficient or a setup is invalid.

## 13. Acceptance criteria
The implementation is complete only when:

1. The new strategy runs independently within the existing bot.
2. Existing strategies continue working without regression.
3. Strategy configuration is independently manageable.
4. Weekly trend and pullback conditions work correctly.
5. Hammer entry triggers use the body high, not the full candle high.
6. Initial stop loss is calculated correctly.
7. Weekly trailing stop works correctly.
8. Daily RSI activation switches trailing-stop management correctly.
9. Existing broker integration executes entries and exits safely.
10. Paper/live isolation is preserved.
11. Database persistence works.
12. Dashboard visibility and controls work.
13. Automated tests pass.
14. The strategy can recover after restart without duplicating orders.

## 14. Implementation approach
Work in phases:

**Phase 1 – Architecture review**

- Inspect the repository.
- Document the current strategy lifecycle and integration points.
- Identify reusable components.
- Present the proposed implementation plan.
**Phase 2 – Strategy implementation**

- Create the independent strategy module.
- Implement indicators, setup detection, entry, stops, and exit logic.
- Integrate existing risk and broker services.
**Phase 3 – Persistence and dashboard**

- Add strategy-specific persistence.
- Add configuration and monitoring to the existing dashboard.
**Phase 4 – Testing**

- Add unit and integration tests.
- Validate calculations and order-state transitions.
- Run regression tests for existing strategies.
**Phase 5 – Delivery**

- Summarize every new and modified file.
- Explain how the strategy works inside the existing bot.
- Provide configuration examples.
- Explain how to enable it in paper-trading mode.
- Provide test results and any remaining limitations.

### Final instruction
Do not start by generating a large amount of code. First inspect the existing Python project and understand its architecture.

Then provide a concise implementation plan showing:

1. Existing components you will reuse.
2. New files/modules you will create.
3. Existing files that need modification.
4. Database changes, if any.
5. Dashboard changes, if any.
6. Potential risks or unresolved trading-rule ambiguities.
After the plan is clear, implement the strategy incrementally while preserving the existing bot's functionality.

**The goal is to add one fully independent, production-quality strategy to my existing trading bot—not to build a second trading bot.**