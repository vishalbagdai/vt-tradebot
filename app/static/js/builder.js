(() => {
  "use strict";
  const TRADE_TOKEN = document.querySelector('meta[name="trade-token"]').content;  // set by the server on each page load (base.html)
  const $ = (id) => document.getElementById(id);

  const store = {
    get(k) { try { return JSON.parse(localStorage.getItem(k)); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* ignore */ } },
  };
  const savedTheme = store.get("od.theme");  // shared with the other pages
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
    });
    const data = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  // ---------- helpers ----------
  const el = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") n.className = v; else if (k === "text") n.textContent = v; else n.setAttribute(k, v);
    }
    for (const k of kids) if (k != null) n.append(k);
    return n;
  };
  const money = (v, sign = false) => v == null ? "–" :
    (sign && v > 0 ? "+" : v < 0 ? "−" : "") + "$" + Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const px = (v) => v == null ? "–" : Number(v).toFixed(2);
  const pnlClass = (v) => v == null ? "" : v > 0 ? "pos" : v < 0 ? "neg" : "";
  const when = (iso) => iso ? new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "–";
  const kv = (label, value, cls = "") => el("div", {}, el("span", { text: label }), el("b", { class: `num ${cls}`, text: value }));
  const badges = (list, okText = "PASS", badText = "FAIL") => {
    const ul = el("ul", { class: "checks" });
    for (const c of list) ul.append(el("li", {}, el("span", { class: `badge ${c.ok ? "ok" : "bad"}`, text: c.ok ? okText : badText }),
      el("div", {}, el("div", { class: "name", text: c.name }), el("div", { class: "detail", text: c.detail }))));
    return ul;
  };

  async function busy(btn, fn) {
    btn.disabled = true;
    try { await fn(); } catch (e) { alert(e.message); } finally { btn.disabled = false; }
  }

  let state = null;
  let settings = null;

  // ---------- state ----------
  function renderState(s) {
    state = s;
    const st = s.strategy;
    $("stamp").textContent = `${s.mode} · ${st.tickers.join(" / ")} · ${s.market.time_et} · updated ${new Date().toLocaleTimeString()}`;

    const banners = $("banners");
    banners.replaceChildren();
    const banner = (cls, ico, text) => banners.append(el("div", { class: `banner ${cls}` }, el("span", { class: "ico", text: ico }), el("span", { text })));
    const h = s.today.halt;
    if (h) banner(h.reason === "max_loss" ? "err" : "warn", "■", `Daily ${h.reason === "max_loss" ? "loss" : "profit"} lock hit at ${when(h.at)} (day P&L ${money(h.pnl, true)}). Trading is stopped until the next session.`);
    if (!st.executable) banner("warn", "!", st.notes[0]);
    if (s.control.blocked_reason) banner("warn", "!", `Trade controls: ${s.control.blocked_reason}. New entries and adds are blocked (exits still run).`);
    if (s.mode.startsWith("LIVE")) banner("warn", "!", "LIVE mode: this strategy sends real orders to Tastytrade.");
    if (!s.engine.running) banner("err", "■", s.engine.note);

    $("auto-toggle").checked = s.engine.auto;
    $("auto-label").textContent = s.engine.auto ? "On" : "Off";
    $("auto-sub").textContent = s.engine.auto ? "Entering, scaling and exiting by itself." : "No automatic entries. Open positions are still protected by stops, exits and locks.";
    $("paper-toggle").checked = s.engine.paper;
    $("paper-label").textContent = s.engine.paper ? "On" : "Off";
    $("paper-sub").textContent = s.mode;
    $("t-strategy").textContent = st.strategy_label.split(" (")[0];
    $("t-strategy-sub").textContent = `${st.timeframe} candles · risk ${st.risk_level}${st.momentum_scaling.enabled ? " · scaling on" : ""}${st.trading_mode.hold_overnight ? " · holds overnight" : ""}`;
    $("t-market").textContent = s.market.open ? "Open" : "Closed";
    $("t-market-sub").textContent = `${s.market.time_et}${s.market.entry_window ? " · entry window" : s.market.flatten ? " · closing positions" : ""}`;
    $("t-today").textContent = money(s.today.total, true);
    $("t-today").className = `value num ${pnlClass(s.today.total)}`;
    $("t-today-sub").textContent = `realized ${money(s.today.realized, true)} · open ${money(s.today.open, true)}`;
    const sm = s.summary;
    $("t-record").textContent = sm.closed ? money(sm.total_pnl, true) : "No trades";
    $("t-record").className = `value num ${pnlClass(sm.total_pnl)}`;
    $("t-record-sub").textContent = sm.closed ? `${sm.closed} closed · ${sm.win_rate}% wins` : "";

    renderLimits(s.today);
    renderPositions(s.positions);
    renderScan(s.engine.auto && Object.keys(s.signals).length ? null : s.last_scan, s.signals);
    if (s.last_backtest && !$("backtest").dataset.filled) renderBacktest(s.last_backtest);
    renderHistory(s.trades);
    renderEvents(s.events);
    const sel = $("bt-symbol"), keep = sel.value;
    sel.replaceChildren(...st.tickers.map((t) => el("option", { text: t })));
    if (st.tickers.includes(keep)) sel.value = keep;
  }

  function renderLimits(t) {
    const nodes = [el("div", { class: "usage" },
      el("span", {}, "Trades today ", el("b", { class: "num", text: `${t.opened} of ${t.max_trades || "∞"}` })),
      el("span", {}, "Losing trades ", el("b", { class: "num", text: String(t.losers) })))];
    const lo = t.max_daily_loss != null ? -t.max_daily_loss : null, hi = t.max_daily_profit;
    if (lo == null && hi == null) {
      nodes.push(el("div", { class: "note", text: "Both daily locks are off." }));
    } else {
      const a = lo ?? Math.min(-Math.abs(t.total) * 2, -100), b = hi ?? Math.max(Math.abs(t.total) * 2, 100);
      const pct = (v) => Math.max(0, Math.min(100, (v - a) / (b - a) * 100));
      nodes.push(el("div", { class: "ruler", role: "img", "aria-label": `Today ${money(t.total, true)}` },
        el("div", { class: "bar" }, el("div", { class: "zero", style: `left:${pct(0)}%` }),
          el("div", { class: "mark", style: `left:${pct(t.total)}%`, title: `Today ${money(t.total, true)}` })),
        el("div", { class: "ends" },
          el("span", { class: "neg", text: lo != null ? `Loss lock ${money(lo)}` : "No loss lock" }),
          el("span", { class: `num ${pnlClass(t.total)}`, text: `Today ${money(t.total, true)}` }),
          el("span", { class: "pos", text: hi != null ? `Profit lock ${money(hi, true)}` : "No profit lock" }))));
    }
    $("limits").replaceChildren(...nodes);
  }

  function renderPositions(list) {
    const box = $("positions");
    $("close-btn").disabled = !list.length;
    if (!list.length) { box.replaceChildren(el("div", { class: "empty", text: "Flat - no open positions." })); return; }
    box.replaceChildren(...list.map((p) => {
      const fills = el("table", {}, el("thead", {}, el("tr", {}, ...["Time", "Fill", "Shares", "Price", "Stop after", "Source"]
        .map((h, i) => el("th", { class: [2, 3, 4].includes(i) ? "r" : "", text: h })))),
        el("tbody", {}, ...p.fills.map((f) => el("tr", {}, el("td", { text: when(f.ts) }), el("td", { text: f.kind }),
          el("td", { class: "r num", text: f.shares }), el("td", { class: "r num", text: px(f.price) }),
          el("td", { class: "r num", text: px(f.stop) }), el("td", { text: f.source || "" })))));
      return el("div", { class: "pos-card" },
        el("div", { class: "legs", text: `#${p.id} · Long ${p.symbol} · opened ${when(p.opened_at)} · ${p.mode}` }),
        el("div", { class: "kv" },
          kv("Shares", `${p.shares}${p.adds ? ` (${p.adds} add${p.adds === 1 ? "" : "s"})` : ""}`),
          kv("Avg price", px(p.avg_price)),
          kv("Price now", `${px(p.price)}${p.price_source ? " · " + p.price_source : ""}`),
          kv("Open P&L", money(p.open_pnl, true), pnlClass(p.open_pnl)),
          kv("Stop", px(p.stop)),
          kv("Target", p.target == null ? "None" : px(p.target)),
          kv("P&L if stopped", money(p.pnl_at_stop, true), pnlClass(p.pnl_at_stop)),
          kv("Next add at", p.next_add == null ? "–" : px(p.next_add)),
          kv("Candles held", String(p.bars_held))),
        el("div", { class: "table-wrap" }, fills));
    }));
  }

  function renderScan(r, signals) {
    const box = $("scan");
    const rows = r ? r.symbols : Object.values(signals || {});
    if (!rows.length) { box.replaceChildren(el("div", { class: "empty", text: "No scan yet. Press Preview scan to run the checklist without trading." })); return; }
    const cards = rows.map((x) => el("div", { class: "sym" },
      el("h3", {}, el("span", { text: x.symbol }), el("span", { class: "note num", text: x.price != null ? px(x.price) : "" })),
      el("p", { class: "decision", text: x.decision }),
      x.rules && x.rules.length ? el("div", { class: "sub-h", text: "Entry rules" }) : null,
      x.rules && x.rules.length ? badges(x.rules) : null,
      x.checks && x.checks.length ? el("div", { class: "sub-h", text: "Checks" }) : null,
      x.checks && x.checks.length ? badges(x.checks) : null));
    const nodes = [el("div", { class: "sig-grid" }, ...cards)];
    if (r) nodes.unshift(el("div", { class: "note", style: "margin-bottom:8px", text: `${r.execute ? "Scan" : "Preview"} at ${when(r.at)} · ${r.mode}` }));
    box.replaceChildren(...nodes);
  }

  function renderBacktest(res) {
    const box = $("backtest");
    box.dataset.filled = "1";
    const m = res.metrics;
    const nodes = [
      el("div", { class: "note", style: "margin:8px 0", text: `${res.symbol} · ${res.strategy_type} · ${res.timeframe} candles · ${res.bars} bars · ${m.days} day(s)${res.at ? " · run " + when(res.at) : ""}` }),
      el("div", { class: "kv" },
        kv("Total P&L", money(m.total_pnl, true), pnlClass(m.total_pnl)),
        kv("Trades", `${m.trades} (${m.wins} W / ${m.losses} L)`),
        kv("Win rate", m.win_rate == null ? "–" : `${m.win_rate}%`),
        kv("Avg win / loss", `${money(m.avg_win)} / ${money(m.avg_loss)}`),
        kv("Profit factor", m.profit_factor == null ? "–" : String(m.profit_factor)),
        kv("Max drawdown", money(-m.max_drawdown)),
        kv("Avg candles held", m.avg_bars_held == null ? "–" : String(m.avg_bars_held)),
        kv("Lock days (loss / profit)", `${m.days_loss_lock} / ${m.days_profit_lock}`)),
    ];
    if (res.trades.length) {
      const head = el("tr", {}, ...["In", "Out", "Max shares", "Adds", "Entry", "Exit", "P&L", "Exit reason"]
        .map((h, i) => el("th", { class: [2, 3, 4, 5, 6].includes(i) ? "r" : "", text: h })));
      const rows = res.trades.slice().reverse().map((t) => el("tr", {},
        el("td", { text: t.entry_time }), el("td", { text: t.exit_time }),
        el("td", { class: "r num", text: t.max_shares }), el("td", { class: "r num", text: t.adds }),
        el("td", { class: "r num", text: px(t.entry_price) }), el("td", { class: "r num", text: px(t.exit_price) }),
        el("td", { class: `r num ${pnlClass(t.pnl)}`, text: money(t.pnl, true) }), el("td", { text: t.reason })));
      nodes.push(el("div", { class: "table-wrap" }, el("table", {}, el("thead", {}, head), el("tbody", {}, ...rows))));
    } else {
      nodes.push(el("div", { class: "empty", text: "No trades in this period with the current strategy." }));
    }
    box.replaceChildren(...nodes);
  }

  function renderHistory(rows) {
    const box = $("history");
    if (!rows.length) { box.replaceChildren(el("div", { class: "empty", text: "No closed trades yet." })); return; }
    const head = el("tr", {}, ...["#", "Opened", "Closed", "Ticker", "Max shares", "Adds", "Exit", "Reason", "P&L", "Mode"]
      .map((h, i) => el("th", { class: [4, 5, 6, 8].includes(i) ? "r" : "", text: h })));
    const body = rows.map((t) => el("tr", {},
      el("td", { text: t.id }), el("td", { text: when(t.opened_at) }), el("td", { text: when(t.closed_at) }),
      el("td", { text: t.symbol }), el("td", { class: "r num", text: t.max_shares }), el("td", { class: "r num", text: t.adds }),
      el("td", { class: "r num", text: px(t.exit_price) }), el("td", { text: t.exit_reason }),
      el("td", { class: `r num ${pnlClass(t.realized_pnl)}`, text: money(t.realized_pnl, true) }),
      el("td", { text: t.is_live ? "Live" : "Paper" })));
    box.replaceChildren(el("table", {}, el("thead", {}, head), el("tbody", {}, ...body)));
  }

  function renderEvents(rows) {
    const box = $("events");
    if (!rows.length) { box.replaceChildren(el("div", { class: "empty", text: "Nothing logged yet." })); return; }
    box.replaceChildren(...rows.map((e) => el("div", {}, el("time", { text: when(e.ts) }), el("span", { class: `lvl-${e.level}`, text: e.message }))));
  }

  async function refresh() {
    try { renderState(await api("/api/builder/state")); }
    catch (e) { $("stamp").textContent = `Could not load state: ${e.message}`; }
  }

  // ---------- tickers ----------
  function renderTickers(v) {
    $("chips").replaceChildren(...v.tickers.map((t) => {
      const on = !v.excluded_tickers.includes(t);
      const box = el("input", { type: "checkbox", "aria-label": `Trade ${t}` });
      box.checked = on;
      box.addEventListener("change", () => tickerOp({ [box.checked ? "tickers_to_include" : "tickers_to_exclude"]: [t] }));
      const rm = el("button", { type: "button", title: `Remove ${t}`, "aria-label": `Remove ${t}`, text: "×" });
      rm.addEventListener("click", () => { if (confirm(`Remove ${t} from the list?`)) tickerOp({ tickers_to_remove: [t] }); });
      return el("label", { class: `chip${on ? "" : " off"}` }, box, t, rm);
    }));
  }

  async function tickerOp(values) {
    const msg = $("ticker-msg");
    try {
      renderSettings(await api("/api/builder/settings", { values }));
      msg.className = "msg ok"; msg.textContent = "Saved.";
      await refresh();
    } catch (e) {
      msg.className = "msg err"; msg.textContent = e.message;
      renderTickers(settings.values);
    }
  }

  $("ticker-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const raw = $("ticker-input").value.trim();
    if (!raw) return;
    busy($("ticker-add"), async () => { await tickerOp({ add_new_ticker: raw }); $("ticker-input").value = ""; });
  });

  // ---------- settings ----------
  const fmt = (spec, v) => spec.type === "pct" ? `${+(v * 100).toFixed(4)}%` : spec.type === "bool" ? (v ? "on" : "off")
    : spec.type === "choice" ? spec.choices[v] : String(v);

  function renderSettings(d) {
    settings = d;
    renderTickers(d.values);
    $("json").textContent = JSON.stringify(d.strategy, null, 2);
    const groups = new Map();
    for (const spec of d.spec) {
      if (!groups.has(spec.group)) groups.set(spec.group, el("fieldset", {}, el("legend", { text: spec.group })));
      const id = `set-${spec.key}`;
      const v = d.values[spec.key];
      let input;
      if (spec.type === "bool") {
        input = el("label", { class: "switch" }, el("input", { type: "checkbox", id, "data-key": spec.key }), el("span", { class: "track" }));
        input.querySelector("input").checked = v;
      } else if (spec.type === "choice") {
        input = el("select", { id, "data-key": spec.key }, ...Object.entries(spec.choices).map(([k, label]) => el("option", { value: k, text: label })));
        input.value = v;
      } else {
        const pct = spec.type === "pct";
        const n = el("input", { type: "number", id, "data-key": spec.key, step: spec.type === "int" ? "1" : "any",
          min: pct ? spec.min * 100 : spec.min, max: pct ? spec.max * 100 : spec.max });
        n.value = pct ? +(v * 100).toFixed(4) : v;
        input = pct ? el("span", { class: "unit" }, n, "%") : n;
      }
      const changed = JSON.stringify(d.values[spec.key]) !== JSON.stringify(d.defaults[spec.key]);
      const row = el("div", { class: "setting", ...(spec.requires ? { "data-requires": spec.requires } : {}) },
        el("div", { class: "row" }, el("label", { class: "lbl", for: id, text: spec.label }), input),
        el("div", { class: "help", text: spec.help }),
        changed ? el("div", { class: "changed", text: `Changed · default is ${fmt(spec, d.defaults[spec.key])}` }) : null);
      groups.get(spec.group).append(row);
    }
    $("groups").replaceChildren(...groups.values());
    $("set-desc").textContent = `Every number, indicator and rule; saved to ${d.file.split(/[\\/]/).pop()}. Choosing a strategy type loads its preset; dimmed values belong to a rule that is off.`;
    updateDim();
    $("set-strategy_type").addEventListener("change", onTypeChange);
  }

  function updateDim() {
    for (const row of document.querySelectorAll("[data-requires]")) {
      const toggle = document.querySelector(`[data-key="${row.dataset.requires}"]`);
      row.classList.toggle("off", !!toggle && !toggle.checked);
    }
  }
  $("groups").addEventListener("change", (ev) => { if (ev.target.type === "checkbox") updateDim(); });

  async function onTypeChange(ev) {
    const type = ev.target.value;
    const label = ev.target.selectedOptions[0].textContent;
    if (!confirm(`Load the ${label} preset?\n\nEntry rules, exit rules, stop, timeframe and scaling are replaced by the preset. Tickers, sizing, risk controls and modes are kept. Unsaved edits are lost.`)) {
      ev.target.value = settings.values.strategy_type;
      return;
    }
    const msg = $("settings-msg");
    try {
      renderSettings(await api("/api/builder/preset", { strategy_type: type }));
      msg.className = "msg ok"; msg.textContent = `Loaded the ${label} preset.`;
      await refresh();
    } catch (e) {
      msg.className = "msg err"; msg.textContent = e.message;
      ev.target.value = settings.values.strategy_type;
    }
  }

  function formValues() {
    const out = {};
    for (const spec of settings.spec) {
      if (spec.key === "strategy_type") continue;  // changed through the preset
      const n = document.querySelector(`[data-key="${spec.key}"]`);
      if (spec.type === "bool") out[spec.key] = n.checked;
      else if (spec.type === "choice") out[spec.key] = n.value;
      else if (n.value.trim() === "") out[spec.key] = "";
      else out[spec.key] = spec.type === "pct" ? Number(n.value) / 100 : Number(n.value);
    }
    return out;
  }

  async function saveValues(values, msgOk, msg = $("settings-msg")) {
    try {
      renderSettings(await api("/api/builder/settings", { values }));
      msg.className = "msg ok"; msg.textContent = msgOk;
      await refresh();
      return true;
    } catch (e) {
      msg.className = "msg err"; msg.textContent = e.message;
      return false;
    }
  }

  $("settings-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    busy($("save-btn"), () => saveValues(formValues(), `Saved ${new Date().toLocaleTimeString()}.`));
  });
  $("revert-btn").addEventListener("click", () => { renderSettings(settings); $("settings-msg").textContent = ""; });
  $("reset-btn").addEventListener("click", () => busy($("reset-btn"), async () => {
    if (!confirm("Go back to the default strategy, tickers and settings?")) return;
    renderSettings(await api("/api/builder/settings/reset", {}));
    $("settings-msg").className = "msg ok"; $("settings-msg").textContent = "Reset to defaults.";
    await refresh();
  }));

  // ---------- modes ----------
  async function toggle(input, key, on, question) {
    if (question && !confirm(question)) { input.checked = !on; return; }
    input.disabled = true;
    const ok = await saveValues({ [key]: on }, `${key === "enable_auto_trading" ? "Auto" : "Paper"} trading turned ${on ? "on" : "off"}.`);
    if (!ok) input.checked = !on;
    input.disabled = false;
  }
  $("auto-toggle").addEventListener("change", (ev) => toggle(ev.target, "enable_auto_trading", ev.target.checked,
    ev.target.checked ? `Turn on auto trading?\n\nThe strategy will enter, scale and exit by itself.\nMode: ${state ? state.mode : ""}` : null));
  $("paper-toggle").addEventListener("change", (ev) => toggle(ev.target, "enable_paper_trading", ev.target.checked,
    ev.target.checked ? null : "Turn off paper trading?\n\nOrders will go to Tastytrade - real orders when DRY_RUN=false in .env, otherwise validated only."));

  // ---------- actions ----------
  $("preview-btn").addEventListener("click", () => busy($("preview-btn"), async () => {
    $("scan").replaceChildren(el("div", { class: "empty", text: "Downloading candles and running the checklist…" }));
    renderScan(await api("/api/builder/scan", { execute: false }));
  }));
  $("trade-btn").addEventListener("click", () => busy($("trade-btn"), async () => {
    if (!confirm(`Run the checklist and buy every ticker that passes?\n\nMode: ${state ? state.mode : ""}`)) return;
    $("scan").replaceChildren(el("div", { class: "empty", text: "Running the checklist…" }));
    renderScan(await api("/api/builder/scan", { execute: true, confirm: true }));
    await refresh();
  }));
  $("close-btn").addEventListener("click", () => busy($("close-btn"), async () => {
    if (!confirm(`Sell every open Strategy Builder position now at market?\n\nMode: ${state ? state.mode : ""}`)) return;
    const r = await api("/api/builder/close-all", { confirm: true });
    if (r.closed < r.open) alert("Not every exit completed - see the event log. The engine keeps retrying.");
    await refresh();
  }));
  $("bt-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    busy($("bt-btn"), async () => {
      $("backtest").replaceChildren(el("div", { class: "empty", text: "Downloading candles and replaying them…" }));
      try {
        renderBacktest(await api("/api/builder/backtest", { symbol: $("bt-symbol").value, days: Number($("bt-days").value) }));
      } catch (e) {
        $("backtest").replaceChildren(el("div", { class: "empty", text: e.message }));
      }
    });
  });
  $("copy-btn").addEventListener("click", async () => {
    try { await navigator.clipboard.writeText($("json").textContent); $("copy-btn").textContent = "Copied"; }
    catch { $("copy-btn").textContent = "Copy failed"; }
    setTimeout(() => { $("copy-btn").textContent = "Copy"; }, 1500);
  });
  $("download-btn").addEventListener("click", () => {
    const blob = new Blob([$("json").textContent], { type: "application/json" });
    const a = el("a", { href: URL.createObjectURL(blob), download: "strategy.json" });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  });

  api("/api/builder/settings").then(renderSettings).catch((e) => { $("settings-msg").className = "msg err"; $("settings-msg").textContent = e.message; });
  refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, 5000);
})();
