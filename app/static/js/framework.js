(() => {
  "use strict";
  const TRADE_TOKEN = document.querySelector('meta[name="trade-token"]').content;  // set by the server (base.html)
  const $ = (id) => document.getElementById(id);
  const POLL_MS = 3000;

  // ---------- theme (shared with the other pages) ----------
  const store = {
    get(k) { try { return JSON.parse(localStorage.getItem(k)); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* ignore */ } },
  };
  const savedTheme = store.get("od.theme");
  if (savedTheme) document.documentElement.dataset.theme = savedTheme;
  $("theme-btn").addEventListener("click", () => {
    const root = document.documentElement;
    const dark = root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    root.dataset.theme = dark ? "light" : "dark";
    store.set("od.theme", root.dataset.theme);
  });

  async function api(path, body) {
    const res = await fetch(path, {
      method: body ? "POST" : "GET",
      headers: { "X-Trade-Token": TRADE_TOKEN, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
      cache: "no-store",
    });
    const data = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  // ---------- helpers ----------
  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null) continue;
      if (k === "class") n.className = v; else if (k === "text") n.textContent = v; else n.setAttribute(k, v);
    }
    for (const k of kids) if (k != null) n.append(k);
    return n;
  };
  const num = (v, d = 2) => v == null ? "–" : Number(v).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
  const money = (v, sign = false) => v == null ? "–" :
    (sign && v > 0 ? "+" : v < 0 ? "−" : "") + "$" + Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const pct = (v) => v == null ? "–" : `${num(v, 2)}%`;
  const tone = (v) => v > 0 ? "pos" : v < 0 ? "neg" : "";
  const when = (ts) => ts ? new Date(ts * 1000).toLocaleString([], { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }) : "–";
  const say = (text, error = false) => { const m = $("message"); m.textContent = text || ""; m.classList.toggle("error", error); };

  function rows(tbody, items, render, cols, empty) {
    tbody.replaceChildren();
    if (!items.length) { tbody.append(el("tr", {}, el("td", { class: "empty", colspan: cols, text: empty }))); return; }
    for (const it of items) tbody.append(render(it));
  }
  const td = (text, cls) => el("td", { class: cls, text: text == null ? "–" : String(text) });

  function tile(k, v, cls) { return el("div", { class: "tile" }, el("div", { class: "k", text: k }), el("div", { class: `v ${cls || ""}`, text: v })); }

  function curve(points, height = 180) {
    const svgNS = "http://www.w3.org/2000/svg";
    if (points.length < 2) return el("p", { class: "muted", text: "No equity data yet." });
    const w = 1000, lo = Math.min(...points), hi = Math.max(...points), span = (hi - lo) || 1;
    const d = points.map((p, i) => `${i ? "L" : "M"}${(i * w / (points.length - 1)).toFixed(1)},${(height - 10 - (p - lo) / span * (height - 24)).toFixed(1)}`).join(" ");
    const svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("viewBox", `0 0 ${w} ${height}`);
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", `Equity from ${money(points[0])} to ${money(points[points.length - 1])}`);
    const path = document.createElementNS(svgNS, "path");
    path.setAttribute("d", d); path.setAttribute("fill", "none"); path.setAttribute("stroke", "var(--accent)");
    path.setAttribute("stroke-width", "2"); path.setAttribute("vector-effect", "non-scaling-stroke");
    const label = (y, t) => { const n = document.createElementNS(svgNS, "text"); n.setAttribute("x", "4"); n.setAttribute("y", y); n.setAttribute("class", "axis"); n.textContent = t; return n; };
    svg.append(path, label(12, money(hi)), label(height - 2, money(lo)));
    return svg;
  }

  // ---------- render ----------
  let state = null;
  let formsReady = false;

  function render(s) {
    state = s;
    const a = s.account;
    $("sub").textContent = `${s.config_file.split(/[\\/]/).slice(-3).join("/")} · default mode ${s.mode}`;
    const alerts = [];
    if (s.config_error) alerts.push(`Configuration error: ${s.config_error}`);
    if (s.safety.emergency.active) alerts.push(`EMERGENCY STOP active (${s.safety.emergency.reason}) - no orders are sent.`);
    if (s.safety.circuit_breaker.open) alerts.push(`Circuit breaker open until ${when(s.safety.circuit_breaker.open_until)}: ${s.safety.circuit_breaker.last_error}`);
    const tc = s.safety.trade_controls;
    if (tc && !tc.trading_enabled) alerts.push("Portal trade controls: trading is STOPPED (stoptrade) - no new entries.");
    else if (tc && tc.cooldown_until) alerts.push(`Portal trade controls: paused until ${tc.cooldown_until}.`);
    if (a.halted_day && a.halted_day === a.day) alerts.push("Account daily shutdown loss hit - flat until the next session.");
    $("banner").hidden = !alerts.length;
    $("banner").textContent = alerts.join("  ·  ");
    const estop = $("estop");
    estop.textContent = s.safety.emergency.active ? "Clear emergency stop" : "Emergency stop";
    estop.classList.toggle("danger", !s.safety.emergency.active);

    $("tiles").replaceChildren(
      tile("Balance", money(a.balance)), tile("Equity", money(a.equity)),
      tile("Day P&L", money(a.day_pnl, true), tone(a.day_pnl)), tile("Realized", money(a.realized, true), tone(a.realized)),
      tile("Open P&L", money(a.unrealized, true), tone(a.unrealized)), tile("Open positions", String(a.open_positions)),
      tile("Open risk", `${money(a.open_risk)} (${pct(a.open_risk_pct)})`), tile("Drawdown", pct(a.drawdown_pct), a.drawdown_pct > 0 ? "neg" : ""),
      tile("Commissions", money(a.commissions)));
    const L = s.limits;
    $("limits").textContent = `Account limits: no entries below −${L.max_daily_loss_pct}% today · flatten at −${L.daily_shutdown_loss_pct}% · ` +
      `max ${L.max_open_positions} positions · max ${L.max_risk_exposure_pct}% equity at risk · ` +
      `notifications: ${(s.notifications.channels || []).join(", ") || "off"}`;

    const positions = [], orders = [], cards = [];
    rows($("strategies"), s.strategies, (st) => {
      const e = st.engine || {};
      (e.positions || []).forEach((p) => positions.push({ ...p, strategy: st.name }));
      (e.open_orders || []).forEach((o) => orders.push(o));
      for (const [sym, c] of Object.entries(e.last_checks || {})) cards.push({ strategy: st.name, symbol: sym, ...c });
      const status = st.running ? el("span", { class: "pill on", text: "running" }) : el("span", { class: "pill", text: st.enabled ? "stopped" : "disabled" });
      const runner = st.runner || {};
      const stale = Object.entries(runner.stale || {}).filter(([, v]) => v).map(([k]) => k);
      const statusCell = el("td", {}, status, stale.length ? el("div", { class: "neg", text: `stale: ${stale.join(", ")}` }) : null,
        runner.last_error ? el("div", { class: "neg", text: runner.last_error }) : null);
      const btn = el("button", { class: "button small", type: "button", text: st.running ? "Stop" : "Start" });
      btn.disabled = st.mode === "backtest";
      btn.addEventListener("click", () => act(st.running ? "/api/framework/stop" : "/api/framework/start", { name: st.name }, `${st.running ? "Stopping" : "Starting"} ${st.name}…`));
      const auto = el("button", { class: "button small", type: "button",
        text: st.auto_execute ? "Auto orders: on" : "Auto orders: off" });
      auto.disabled = st.mode === "backtest";
      auto.title = "Toggle order submission for this strategy; monitoring and signal generation continue.";
      auto.addEventListener("click", () => act("/api/framework/auto-execute",
        { name: st.name, enabled: !st.auto_execute }, `Updating automatic execution for ${st.name}…`));
      const decision = Object.values(e.last_checks || {}).map((c) => c.decision).filter(Boolean)[0] || "–";
      return el("tr", {},
        el("td", {}, el("strong", { text: st.name }), el("div", { class: "muted", text: st.class })),
        el("td", {}, el("span", { class: `pill ${st.mode}`, text: st.mode })),
        td(`${st.symbols.join(", ")} · ${st.timeframe} · acct ${st.account_id}`),
        statusCell,
        td(e.capital != null ? money(e.capital) : "–", "num"),
        el("td", { class: `num ${tone(e.day_pnl)}`, text: e.day_pnl != null ? money(e.day_pnl, true) : "–" }),
        td(`${st.risk.sizing} ${st.risk.risk_per_trade_pct}% · max ${st.risk.max_open_positions} pos`),
        el("td", { class: "wrap-cell", text: decision }),
        el("td", {}, btn, auto));
    }, 9, "No strategies in the configuration.");

    rows($("positions"), positions, (p) => el("tr", {},
      td(p.strategy), td(p.symbol), td(p.side + (p.runner_active ? " (runner)" : "")), td(p.qty, "num"), td(num(p.avg_price), "num"),
      td(num(p.mark), "num"), td(num(p.stop), "num"), td(num(p.target), "num"),
      el("td", { class: `num ${tone(p.open_pnl)}`, text: money(p.open_pnl, true) })), 9, "Flat.");
    rows($("orders"), orders, (o) => el("tr", {},
      td(o.strategy), td(o.symbol), td(o.intent), td(o.side), td(o.qty, "num"), td(o.type), td(num(o.limit_price), "num"),
      td(num(o.stop_price), "num"), td(o.status)), 9, "No working orders.");

    $("signals").replaceChildren(...(cards.length ? cards.map((c) => el("div", { class: "card" },
      el("h3", { text: `${c.strategy} · ${c.symbol} · ${c.time} · ${num(c.price)}` }),
      el("ul", {}, ...c.checks.map((k) => el("li", {}, el("span", { class: `mark ${k.ok ? "pos" : "neg"}`, text: k.ok ? "✓" : "✗" }),
        el("span", { text: k.name }), el("span", { class: "detail", text: k.detail })))),
      el("div", { class: "muted", text: `Decision: ${c.decision}` }))) : [el("p", { class: "muted", text: "No bars evaluated yet - start a paper or live strategy." })]));

    $("equity").replaceChildren(curve(s.equity_curve.map((p) => p.equity)));
    rows($("history"), s.trade_history, (t) => el("tr", {},
      td(when(t.exit_ts)), td(t.strategy), el("td", {}, el("span", { class: `pill ${t.mode}`, text: t.mode })), td(t.symbol), td(t.side),
      td(t.qty, "num"), td(num(t.entry_price), "num"), td(num(t.exit_price), "num"),
      el("td", { class: `num ${tone(t.pnl)}`, text: money(t.pnl, true) }), td(t.r_multiple == null ? "–" : num(t.r_multiple), "num"),
      el("td", { class: "wrap-cell", text: t.exit_reason })), 11, "No closed paper or live trades yet.");

    renderDetails(s);
    if (!formsReady) setupForms(s);
    renderJob(s);
  }

  // ---------- strategy details (strategies with a settings schema / report) ----------
  function renderDetails(s) {
    const list = s.strategies.filter((st) => st.has_settings);
    $("details-section").hidden = !list.length;
    $("details").replaceChildren(...list.map((st) => {
      const e = st.engine || {};
      const rep = e.strategy_state || {};
      const hist = st.history || {};
      const perf = hist.performance || {};
      const kids = [el("h3", {}, document.createTextNode(`${st.name} `),
        el("span", { class: `pill ${st.mode}`, text: st.mode }), document.createTextNode(` ${st.running ? "running" : "stopped"} · ${st.symbols.join(", ")}`))];
      kids.push(el("div", { class: "tiles" },
        tile("Trades", String(perf.trades || 0)), tile("Win rate", pct(perf.win_rate)),
        tile("Avg win", money(perf.avg_win)), tile("Avg loss", money(perf.avg_loss)),
        tile("Profit factor", num(perf.profit_factor)), tile("Max drawdown", money(perf.max_drawdown)),
        tile("Net P&L", money(perf.net_pnl, true), tone(perf.net_pnl)), tile("Avg hold (days)", num(perf.avg_holding_days, 1))));
      const latest = Object.values(rep.latest || {});
      kids.push(el("h4", { text: "Latest weekly evaluation" }), table(latest.map((r) => ({
        symbol: r.symbol, week: r.week, setup: r.ok ? "VALID" : "no", failed: (r.failed || []).join(", ") || "–",
        "EMA fast": r.levels?.ema_fast, "EMA slow": r.levels?.ema_slow, "weekly RSI": r.levels?.rsi_weekly,
        trigger: r.trigger, "initial stop": r.stop })), ["symbol", "week", "setup", "failed", "EMA fast", "EMA slow", "weekly RSI", "trigger", "initial stop"]));
      kids.push(el("h4", { text: "Detected weekly setups" }), (rep.setups || []).length ? table(rep.setups.map((r) => ({
        symbol: r.symbol, week: r.week, "hammer O/H/L/C": r.hammer ? `${num(r.hammer.o)} / ${num(r.hammer.h)} / ${num(r.hammer.l)} / ${num(r.hammer.c)}` : "–",
        "body high": r.levels?.body_high, trigger: r.trigger, "initial stop": r.stop, support: r.levels?.support_ema })),
        ["symbol", "week", "hammer O/H/L/C", "body high", "trigger", "initial stop", "support"]) : el("p", { class: "muted", text: "None since the strategy started." }));
      const pending = (e.open_orders || []).filter((o) => o.intent === "entry");
      kids.push(el("h4", { text: "Pending entry orders" }), pending.length ? table(pending.map((o) => ({
        symbol: o.symbol, type: o.type, qty: o.qty, stop: o.stop_price, limit: o.limit_price, tif: o.tif, status: o.status,
        "bars alive": o.bars_alive })), ["symbol", "type", "qty", "stop", "limit", "tif", "status", "bars alive"]) : el("p", { class: "muted", text: "None." }));
      const pos = e.positions || [];
      kids.push(el("h4", { text: "Open positions" }), pos.length ? el("div", { class: "table-wrap" }, el("table", {},
        el("thead", {}, el("tr", {}, ...["Symbol", "Qty", "Avg", "Mark", "Initial stop", "Current stop", "Trailing", "Daily RSI", "Open P&L"].map((h) => el("th", { text: h })))),
        el("tbody", {}, ...pos.map((p) => { const m = (p.meta || {}).wept || {}; return el("tr", {},
          td(p.symbol), td(p.qty, "num"), td(num(p.avg_price), "num"), td(num(p.mark), "num"), td(num(p.initial_stop), "num"),
          td(num(p.stop), "num"), el("td", {}, el("span", { class: `pill ${m.trail_mode || "weekly"}`, text: m.trail_mode || "weekly" })),
          td(num(m.daily_rsi, 1), "num"), el("td", { class: `num ${tone(p.open_pnl)}`, text: money(p.open_pnl, true) })); })))) :
        el("p", { class: "muted", text: "Flat." }));
      kids.push(el("h4", { text: `Completed trades (${hist.mode || st.mode})` }), (hist.trades || []).length ? table(hist.trades.map((t) => ({
        exit: when(t.exit_ts), symbol: t.symbol, qty: t.qty, entry: t.entry_price, "exit px": t.exit_price, pnl: t.pnl, R: t.r_multiple,
        reason: t.exit_reason })), ["exit", "symbol", "qty", "entry", "exit px", "pnl", "R", "reason"]) : el("p", { class: "muted", text: "None yet." }));
      kids.push(el("h4", { text: "Execution and error log" }), el("pre", { class: "log" }, ...((hist.events || []).length ? hist.events.map((ev) =>
        el("div", { class: ev.level === "error" ? "error" : "", text: `${when(ev.ts)}  ${ev.level}  ${ev.message}` })) : [document.createTextNode("No events.")])));
      if (hist.error || rep.error) kids.push(el("p", { class: "neg", text: hist.error || rep.error }));
      return el("div", { class: "detail-block" }, ...kids);
    }));
    const sel = $("set-name");
    const names = list.map((st) => st.name);
    $("settings-section").hidden = !names.length;
    if ([...sel.options].map((o) => o.value).join() !== names.join()) {
      sel.replaceChildren(...names.map((n) => el("option", { value: n, text: n })));
    }
  }

  // ---------- strategy settings form ----------
  let settings = null;
  function fieldInput(f, value, locked) {
    const id = `set-${f.path.replace(/\W/g, "-")}`;
    let input;
    if (f.type === "bool") {
      input = el("input", { type: "checkbox", id });
      input.checked = !!value;
    } else if (f.type === "select") {
      input = el("select", { id }, ...f.options.map((o) => el("option", { value: o, text: o || "(framework default)" })));
      input.value = value == null ? "" : value;
    } else {
      input = el("input", { id, type: f.type === "int" || f.type === "float" ? "number" : "text",
        step: f.type === "int" ? "1" : f.type === "float" ? "any" : null, min: f.min, max: f.max });
      input.value = value == null ? "" : Array.isArray(value) ? value.join(", ") : value;
    }
    input.dataset.path = f.path;
    input.dataset.type = f.type;
    input.disabled = locked;
    const hint = f.help || (locked ? "set in framework.yaml" : null);
    return f.type === "bool"
      ? el("label", { class: `bool${locked ? " locked" : ""}`, for: id }, input, document.createTextNode(f.label))
      : el("label", { class: locked ? "locked" : null, for: id }, document.createTextNode(f.label), input,
        hint ? el("span", { class: "hint", text: hint }) : null);
  }

  async function loadSettings() {
    const name = $("set-name").value;
    if (!name) return;
    try {
      settings = await api(`/api/framework/strategy-settings/${encodeURIComponent(name)}`);
    } catch (e) { say(e.message, true); return; }
    $("set-file").textContent = `${settings.file}${settings.running ? " · stop the strategies before saving" : ""}`;
    $("set-form").replaceChildren(...settings.schema.map((g) => el("fieldset", {}, el("legend", { text: g.group }),
      ...g.fields.map((f) => fieldInput(f, settings.values[f.path], settings.locked.includes(f.path))))));
    $("set-save").disabled = false;
  }

  async function saveSettings() {
    if (!settings) return;
    const values = {};
    for (const input of $("set-form").querySelectorAll("[data-path]")) {
      if (input.disabled) continue;
      const t = input.dataset.type;
      values[input.dataset.path] = t === "bool" ? input.checked : input.value;
    }
    let confirmLive = false;
    if (values.mode === "live" && settings.values.mode !== "live") {
      if (!confirm("Switch this strategy to LIVE trading? Real orders still also need framework.live_confirm and DRY_RUN=false.")) return;
      confirmLive = true;
    }
    say("Saving settings…");
    try {
      settings = await api("/api/framework/strategy-settings", { name: settings.name, values, confirm_live: confirmLive });
      say(`Saved ${settings.saved} and reloaded the configuration.`);
      formsReady = false;
      await loadSettings();
    } catch (e) { say(e.message, true); }
    refresh();
  }
  $("set-load").addEventListener("click", loadSettings);
  $("set-save").addEventListener("click", saveSettings);

  function setupForms(s) {
    formsReady = true;
    $("bt-strategies").replaceChildren(...s.strategies.map((st, i) =>
      el("label", {}, Object.assign(el("input", { type: "checkbox", value: st.name }), { checked: i === 0 }), st.name)));
    $("opt-name").replaceChildren(...s.strategies.map((st) => el("option", { value: st.name, text: st.name })));
    api("/api/framework/config").then((c) => {
      $("config-file").textContent = c.file;
      $("config-text").textContent = c.text || JSON.stringify(c.config, null, 2);
      const sel = $("bt-provider");
      for (const name of Object.keys(c.config.data_providers || {})) sel.append(el("option", { value: name, text: name }));
    }).catch((e) => say(e.message, true));
  }

  function metricTiles(m) {
    return el("div", { class: "tiles" },
      tile("Net profit", money(m.net_profit, true), tone(m.net_profit)), tile("Profit factor", num(m.profit_factor, 2)),
      tile("Sharpe", num(m.sharpe, 2)), tile("Sortino", num(m.sortino, 2)), tile("Calmar", num(m.calmar, 2)),
      tile("Win rate", pct(m.win_rate)), tile("Trades", String(m.trades)), tile("Avg trade", money(m.avg_trade, true), tone(m.avg_trade)),
      tile("Expectancy", money(m.expectancy, true)), tile("Largest win", money(m.largest_win)), tile("Largest loss", money(m.largest_loss)),
      tile("Max drawdown", `${money(m.max_drawdown)} (${pct(m.max_drawdown_pct)})`), tile("Recovery factor", num(m.recovery_factor, 2)));
  }

  function reportLinks(urls) {
    if (!urls) return null;
    const links = [];
    if (urls.html) links.push(el("a", { href: urls.html, target: "_blank", rel: "noopener", text: "HTML report" }));
    if (urls.xlsx) links.push(el("a", { href: urls.xlsx, text: "Excel" }));
    for (const u of urls.csv || []) links.push(el("a", { href: u, text: u.split("/").pop() }));
    return el("div", { class: "links" }, ...links);
  }

  function renderJob(s) {
    const job = s.job;
    const busy = job && job.status === "running";
    $("bt-run").disabled = $("opt-run").disabled = !!busy;
    const bt = s.last_backtest;
    const btBox = $("bt-result");
    if (busy && job.kind === "backtest") btBox.replaceChildren(el("p", { class: "muted", text: `Running backtest ${job.label}…` }));
    else if (job && job.kind === "backtest" && job.status === "failed") btBox.replaceChildren(el("p", { class: "neg", text: job.error }));
    else if (bt) {
      const perStrategy = Object.entries(bt.by_strategy || {}).map(([name, metrics]) =>
        el("div", { class: "strategy-metrics" }, el("h3", { text: `${name} performance` }), metricTiles(metrics)));
      btBox.replaceChildren(
        el("p", { class: "muted", text: `${bt.strategies.map((x) => x.name).join(" + ")} · ${bt.start?.slice(0, 16)} → ${bt.end?.slice(0, 16)} · ${bt.elapsed_seconds}s` }),
        metricTiles(bt.metrics), ...perStrategy, reportLinks(bt.report_urls),
        el("div", { class: "chart" }, curve(bt.equity.map((p) => p.equity))));
    }
    const op = s.last_optimization;
    const opBox = $("opt-result");
    if (busy && job.kind === "optimization") opBox.replaceChildren(el("p", { class: "muted", text: `Optimizing ${job.label}… this can take a while.` }));
    else if (job && job.kind === "optimization" && job.status === "failed") opBox.replaceChildren(el("p", { class: "neg", text: job.error }));
    else if (op) {
      const parts = [el("p", {}, el("strong", { text: `${op.method} · objective ${op.objective}` }),
        document.createTextNode(op.best ? ` · best ${JSON.stringify(op.best)}` : op.efficiency != null ? ` · walk-forward efficiency ${op.efficiency}` : ""))];
      parts.push(reportLinks(op.report_urls));
      if (op.method === "walk_forward" && op.oos_metrics) {
        parts.push(el("p", { class: "muted", text: "Out-of-sample (all test windows)" }), metricTiles(op.oos_metrics));
        const cols = ["window", "best", "is_net_profit", "oos_net_profit", "oos_trades"];
        parts.push(table(op.windows || [], cols));
      } else if (op.ranking && op.ranking.length) {
        const cols = Object.keys(op.ranking[0]).filter((k) => !["error", "_trades"].includes(k));
        parts.push(table(op.ranking.slice(0, 25), ["rank", ...cols.filter((k) => k !== "rank")]));
      }
      opBox.replaceChildren(...parts.filter(Boolean));
    }
  }

  function table(items, cols) {
    const fmt = (v) => v == null ? "–" : typeof v === "object" ? JSON.stringify(v) : typeof v === "number" ? num(v, Number.isInteger(v) ? 0 : 3) : String(v);
    return el("div", { class: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, ...cols.map((c) => el("th", { text: c })))),
      el("tbody", {}, ...items.map((r) => el("tr", {}, ...cols.map((c) => td(fmt(r[c]))))))));
  }

  // ---------- actions ----------
  async function act(path, body, busyText) {
    say(busyText || "Working…");
    try {
      const out = await api(path, body || {});
      const errs = out.errors && Object.entries(out.errors);
      say(errs && errs.length ? errs.map(([k, v]) => `${k}: ${v}`).join(" · ") : "Done.", !!(errs && errs.length));
    } catch (e) { say(e.message, true); }
    refresh();
  }

  $("refresh").addEventListener("click", () => refresh());
  $("reload").addEventListener("click", () => { formsReady = false; act("/api/framework/reload", {}, "Reloading configuration…"); });
  $("start-all").addEventListener("click", () => act("/api/framework/start", {}, "Starting enabled strategies…"));
  $("stop-all").addEventListener("click", () => act("/api/framework/stop", {}, "Stopping…"));
  $("estop").addEventListener("click", () => {
    if (state && state.safety.emergency.active) {
      if (confirm("Clear the emergency stop? Strategies stay stopped until you start them.")) act("/api/framework/emergency-clear", { confirm: true });
      return;
    }
    if (confirm("EMERGENCY STOP: block every order and close every framework position at market?")) {
      act("/api/framework/emergency-stop", { confirm: true, reason: "dashboard" }, "Emergency stop…");
    }
  });
  $("bt-run").addEventListener("click", () => {
    const names = [...document.querySelectorAll("#bt-strategies input:checked")].map((i) => i.value);
    act("/api/framework/backtest", { names, days: $("bt-days").value || null, provider: $("bt-provider").value || null }, "Backtest started…");
  });
  $("opt-run").addEventListener("click", () => {
    act("/api/framework/optimize", { name: $("opt-name").value, method: $("opt-method").value || null, days: $("opt-days").value || null }, "Optimization started…");
  });

  async function refresh() {
    try { render(await api("/api/framework/state")); }
    catch (e) { say(e.message, true); }
  }
  refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, POLL_MS);
})();
