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
  const side = (d) => d === 1 ? "Long" : "Short";
  const kv = (label, value, cls = "") => el("div", {}, el("span", { text: label }), el("b", { class: `num ${cls}`, text: value }));

  async function busy(btn, fn) {
    btn.disabled = true;
    try { await fn(); } catch (e) { alert(e.message); } finally { btn.disabled = false; }
  }

  let state = null;
  let settings = null;

  function renderState(s) {
    state = s;
    $("stamp").textContent = `${s.mode} · ${s.symbols.join(" / ")} · ${s.market.time_et} · updated ${new Date().toLocaleTimeString()}`;

    const banners = $("banners");
    banners.replaceChildren();
    const banner = (cls, ico, text) => banners.append(el("div", { class: `banner ${cls}` },
      el("span", { class: "ico", text: ico }), el("span", { text })));
    const h = s.today.halt;
    if (h) banner(h.reason === "max_loss" ? "err" : "warn", "■",
      `Daily ${h.reason === "max_loss" ? "max loss" : "max profit"} reached at ${when(h.at)} (day P&L ${money(h.pnl, true)}). Trading is stopped until midnight ET.`);
    if (s.today.count_limit && !h) banner("warn", "!", `${s.today.count_limit[0].toUpperCase() + s.today.count_limit.slice(1)} reached (${s.today.opened} trades, ${s.today.losers} losing). No new entries until midnight ET; an open position is still managed.`);
    if (s.control.blocked_reason) banner("warn", "!", `Trade controls: ${s.control.blocked_reason}. New entries and adds are blocked (exits still run).`);
    if (s.mode.startsWith("LIVE")) banner("warn", "!", "LIVE mode: this strategy sends real share orders to Tastytrade.");
    if (!s.engine.running) banner("err", "■", "The background engine thread is not running - restart the dashboard.");

    $("engine-toggle").checked = s.engine.enabled;
    $("engine-label").textContent = s.engine.enabled ? "On" : "Off";
    $("engine-sub").textContent = s.engine.enabled
      ? "Entering, scaling and exiting automatically."
      : "No new entries or adds. Open positions are still exited on stops, momentum loss and daily limits.";
    $("t-mode").textContent = s.mode.split(" (")[0];
    $("t-mode-sub").textContent = s.mode.includes("(") ? s.mode.slice(s.mode.indexOf("(") + 1, -1) : (s.mode.startsWith("LIVE") ? "Real orders" : "Simulated fills, no orders sent");
    $("t-market").textContent = s.market.open ? "Open" : "Closed";
    $("t-market-sub").textContent = `${s.market.time_et}${s.market.entry_window ? " · entry window" : s.market.flatten ? " · flattening" : ""}`;
    const today = $("t-today");
    today.textContent = money(s.today.total, true);
    today.className = `value num ${pnlClass(s.today.total)}`;
    $("t-today-sub").textContent = `realized ${money(s.today.realized, true)} · open ${money(s.today.open, true)}`;
    const sm = s.summary;
    $("t-record").textContent = sm.closed ? money(sm.total_pnl, true) : "No trades";
    $("t-record").className = `value num ${pnlClass(sm.total_pnl)}`;
    $("t-record-sub").textContent = sm.closed ? `${sm.closed} closed · ${sm.win_rate}% wins · ${sm.avg_adds} adds avg` : "";

    renderLimits(s.today);
    renderPositions(s.positions);
    renderScan(s.engine.enabled && Object.keys(s.signals).length ? null : s.last_scan, s.signals);
    if (s.last_backtest && !$("backtest").dataset.filled) renderBacktest(s.last_backtest);
    renderHistory(s.trades);
    renderEvents(s.events);
  }

  function renderLimits(t) {
    const lo = -t.max_loss, hi = t.max_profit;
    const pct = (v) => Math.max(0, Math.min(100, (v - lo) / (hi - lo) * 100));
    const bar = el("div", { class: "bar" }, el("div", { class: "zero", style: `left:${pct(0)}%` }),
      el("div", { class: "mark", style: `left:${pct(t.total)}%`, title: `Today ${money(t.total, true)}` }));
    const cap = (n, max) => `${n} of ${max || "∞"}`;
    const usage = el("div", { class: "usage" },
      el("span", {}, "Trades today ", el("b", { class: `num ${t.max_trades && t.opened >= t.max_trades ? "neg" : ""}`, text: cap(t.opened, t.max_trades) })),
      el("span", {}, "Losing trades ", el("b", { class: `num ${t.max_losers && t.losers >= t.max_losers ? "neg" : ""}`, text: cap(t.losers, t.max_losers) })),
      t.count_limit ? el("span", { class: "neg", text: `${t.count_limit} reached - no new entries today` }) : null);
    $("limits").replaceChildren(usage, el("div", { class: "ruler", role: "img",
      "aria-label": `Today ${money(t.total, true)} between max loss ${money(lo)} and max profit ${money(hi, true)}` },
      bar, el("div", { class: "ends" },
        el("span", { class: "neg", text: `Max loss ${money(lo)}` }),
        el("span", { class: `num ${pnlClass(t.total)}`, text: `Today ${money(t.total, true)}` }),
        el("span", { class: "pos", text: `Max profit ${money(hi, true)}` }))));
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
        el("div", { class: "legs", text: `#${p.id} · ${side(p.direction)} ${p.symbol} · opened ${when(p.opened_at)} · ${p.mode}` }),
        el("div", { class: "kv" },
          kv("Shares", `${p.shares} (${p.adds} add${p.adds === 1 ? "" : "s"})`),
          kv("Avg price", px(p.avg_price)),
          kv("Price now", `${px(p.price)}${p.price_source ? " · " + p.price_source : ""}`),
          kv("Open P&L", money(p.open_pnl, true), pnlClass(p.open_pnl)),
          kv("Stop (whole position)", px(p.stop)),
          kv("P&L if stopped", money(p.pnl_at_stop, true), pnlClass(p.pnl_at_stop)),
          kv("Next add at", p.next_add == null ? "No more adds" : px(p.next_add)),
          kv("Bars held", `${p.bars_held} · ${p.bars_since_best} since best`)),
        el("div", { class: "table-wrap" }, fills));
    }));
  }

  function renderScan(r, signals) {
    const box = $("scan");
    const syms = r ? r.symbols : Object.values(signals || {}).map((sig) => ({ symbol: sig.symbol, signal: sig, checks: [], decision: sig.managing ? `Managing position: ${sig.managing}` : sig.reason }));
    if (!syms.length) { box.replaceChildren(el("div", { class: "empty", text: "No scan yet. Press Preview scan to read the signals without trading." })); return; }
    const cards = syms.map((x) => {
      const sig = x.signal;
      const head = el("h3", {}, el("span", { text: x.symbol }),
        el("span", { class: "note num", text: sig && sig.price != null ? `${px(sig.price)} · avg range ${px(sig.atr)}` : "" }));
      const list = el("ul", { class: "checks" });
      for (const g of (sig ? sig.signals : [])) {
        const cls = g.direction === 1 ? "up" : g.direction === -1 ? "down" : "none";
        list.append(el("li", {}, el("span", { class: `badge ${cls}`, text: g.direction === 1 ? "LONG" : g.direction === -1 ? "SHORT" : "—" }),
          el("div", {}, el("div", { class: "name", text: g.name }), el("div", { class: "detail", text: g.detail }))));
      }
      for (const c of x.checks) {
        list.append(el("li", {}, el("span", { class: `badge ${c.ok ? "ok" : "bad"}`, text: c.ok ? "PASS" : "FAIL" }),
          el("div", {}, el("div", { class: "name", text: c.name }), el("div", { class: "detail", text: c.detail }))));
      }
      return el("div", { class: "sym" }, head, el("p", { class: "decision", text: x.decision }), list);
    });
    const nodes = [el("div", { class: "sig-grid" }, ...cards)];
    if (r) nodes.unshift(el("div", { class: "note", style: "margin-bottom:8px", text: `${r.execute ? "Scan" : "Preview"} at ${when(r.at)} · ${r.mode}` }));
    box.replaceChildren(...nodes);
  }

  function renderBacktest(res) {
    const box = $("backtest");
    box.dataset.filled = "1";
    const m = res.metrics;
    const nodes = [
      el("div", { class: "note", style: "margin:8px 0", text: `${res.symbol} · ${res.interval} candles · ${res.bars} bars · ${m.days} day(s)${res.at ? " · run " + when(res.at) : ""}` }),
      el("div", { class: "kv" },
        kv("Total P&L", money(m.total_pnl, true), pnlClass(m.total_pnl)),
        kv("Trades", `${m.trades} (${m.wins} W / ${m.losses} L)`),
        kv("Win rate", m.win_rate == null ? "–" : `${m.win_rate}%`),
        kv("Avg win / loss", `${money(m.avg_win)} / ${money(m.avg_loss)}`),
        kv("Profit factor", m.profit_factor == null ? "–" : String(m.profit_factor)),
        kv("Max drawdown", money(-m.max_drawdown)),
        kv("Avg adds", m.avg_adds == null ? "–" : String(m.avg_adds)),
        kv("Limit days (loss / profit)", `${m.days_max_loss} / ${m.days_max_profit}`)),
    ];
    if (res.trades.length) {
      const head = el("tr", {}, ...["Day", "In", "Out", "Side", "Max shares", "Adds", "Entry", "Exit", "P&L", "Exit reason"]
        .map((h, i) => el("th", { class: [4, 5, 6, 7, 8].includes(i) ? "r" : "", text: h })));
      const rows = res.trades.slice().reverse().map((t) => el("tr", {},
        el("td", { text: t.day }), el("td", { text: t.entry_time }), el("td", { text: t.exit_time }), el("td", { text: t.direction }),
        el("td", { class: "r num", text: t.max_shares }), el("td", { class: "r num", text: t.adds }),
        el("td", { class: "r num", text: px(t.entry_price) }), el("td", { class: "r num", text: px(t.exit_price) }),
        el("td", { class: `r num ${pnlClass(t.pnl)}`, text: money(t.pnl, true) }), el("td", { text: t.reason })));
      nodes.push(el("div", { class: "table-wrap" }, el("table", {}, el("thead", {}, head), el("tbody", {}, ...rows))));
    } else {
      nodes.push(el("div", { class: "empty", text: "No trades in this period with the current settings." }));
    }
    box.replaceChildren(...nodes);
  }

  function renderHistory(rows) {
    const box = $("history");
    if (!rows.length) { box.replaceChildren(el("div", { class: "empty", text: "No closed trades yet." })); return; }
    const head = el("tr", {}, ...["#", "Opened", "Closed", "Symbol", "Side", "Max shares", "Adds", "Exit", "Reason", "P&L", "Mode"]
      .map((h, i) => el("th", { class: [5, 6, 7, 9].includes(i) ? "r" : "", text: h })));
    const body = rows.map((t) => el("tr", {},
      el("td", { text: t.id }), el("td", { text: when(t.opened_at) }), el("td", { text: when(t.closed_at) }),
      el("td", { text: t.symbol }), el("td", { text: side(t.direction) }),
      el("td", { class: "r num", text: t.max_shares }), el("td", { class: "r num", text: t.adds }),
      el("td", { class: "r num", text: px(t.exit_price) }), el("td", { text: t.exit_reason }),
      el("td", { class: `r num ${pnlClass(t.realized_pnl)}`, text: money(t.realized_pnl, true) }),
      el("td", { text: t.is_live ? "Live" : "Paper" })));
    box.replaceChildren(el("table", {}, el("thead", {}, head), el("tbody", {}, ...body)));
  }

  function renderEvents(rows) {
    const box = $("events");
    if (!rows.length) { box.replaceChildren(el("div", { class: "empty", text: "Nothing logged yet." })); return; }
    box.replaceChildren(...rows.map((e) => el("div", {},
      el("time", { text: when(e.ts) }), el("span", { class: `lvl-${e.level}`, text: e.message }))));
  }

  async function refresh() {
    try { renderState(await api("/api/momentum/state")); }
    catch (e) { $("stamp").textContent = `Could not load state: ${e.message}`; }
  }

  // ---------- settings ----------
  const fmt = (spec, v) => spec.type === "pct" ? `${+(v * 100).toFixed(4)}%` : spec.type === "bool" ? (v ? "on" : "off")
    : spec.type === "choice" ? spec.choices[v] : String(v);

  function renderSettings(d) {
    settings = d;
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
      const changed = d.values[spec.key] !== d.defaults[spec.key];
      groups.get(spec.group).append(el("div", { class: "setting" },
        el("div", { class: "row" }, el("label", { class: "lbl", for: id, text: spec.label }), input),
        el("div", { class: "help", text: spec.help }),
        changed ? el("div", { class: "changed", text: `Changed · config.py default is ${fmt(spec, d.defaults[spec.key])}` }) : null));
    }
    $("groups").replaceChildren(...groups.values());
    for (const n of document.querySelectorAll("[data-limit]")) n.value = d.values[n.dataset.limit];
    $("set-desc").textContent = `Defaults come from config.py; changes here are saved to ${d.file.split(/[\\/]/).pop()} on top of them.`;
  }

  function formValues() {
    const out = {};
    for (const spec of settings.spec) {
      const n = document.querySelector(`[data-key="${spec.key}"]`);
      if (spec.type === "bool") out[spec.key] = n.checked;
      else if (spec.type === "choice") out[spec.key] = n.value;
      else if (n.value.trim() === "") out[spec.key] = "";
      else out[spec.key] = spec.type === "pct" ? Number(n.value) / 100 : Number(n.value);
    }
    return out;
  }

  async function saveSettings(values, msgOk, msg = $("settings-msg")) {
    const live = values.MOM_LIVE === true && settings.values.MOM_LIVE !== true;
    if (live && !confirm("Turn on LIVE orders? With DRY_RUN=false in .env the strategy will send real share orders to Tastytrade.")) return false;
    try {
      renderSettings(await api("/api/momentum/settings", { values }));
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
    busy($("save-btn"), () => saveSettings(formValues(), `Saved ${new Date().toLocaleTimeString()}.`));
  });
  $("limit-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const values = {};
    for (const n of document.querySelectorAll("[data-limit]")) values[n.dataset.limit] = n.value.trim() === "" ? "" : Number(n.value);
    busy($("lim-save"), () => saveSettings(values, `Limits saved ${new Date().toLocaleTimeString()}.`, $("lim-msg")));
  });
  $("revert-btn").addEventListener("click", () => { renderSettings(settings); $("settings-msg").textContent = ""; });
  $("reset-btn").addEventListener("click", () => busy($("reset-btn"), async () => {
    if (!confirm("Remove every change made on this page and go back to the config.py defaults?")) return;
    renderSettings(await api("/api/momentum/settings/reset", {}));
    $("settings-msg").className = "msg ok"; $("settings-msg").textContent = "Reset to config.py defaults.";
    await refresh();
  }));

  $("engine-toggle").addEventListener("change", async (ev) => {
    const on = ev.target.checked;
    ev.target.disabled = true;
    const ok = await saveSettings({ MOM_ENGINE_ENABLED: on }, `Automatic trading turned ${on ? "on" : "off"}.`);
    if (!ok) ev.target.checked = !on;
    ev.target.disabled = false;
  });

  // ---------- actions ----------
  $("preview-btn").addEventListener("click", () => busy($("preview-btn"), async () => {
    $("scan").replaceChildren(el("div", { class: "empty", text: "Downloading candles and reading the signals…" }));
    renderScan(await api("/api/momentum/scan", { execute: false }));
  }));
  $("trade-btn").addEventListener("click", () => busy($("trade-btn"), async () => {
    if (!confirm(`Read the signals now and enter any ETF whose checklist passes?\n\nMode: ${state ? state.mode : ""}`)) return;
    $("scan").replaceChildren(el("div", { class: "empty", text: "Running the checklist…" }));
    renderScan(await api("/api/momentum/scan", { execute: true, confirm: true }));
    await refresh();
  }));
  $("close-btn").addEventListener("click", () => busy($("close-btn"), async () => {
    if (!confirm(`Close every open momentum position now at market?\n\nMode: ${state ? state.mode : ""}`)) return;
    const r = await api("/api/momentum/close-all", { confirm: true });
    if (r.closed < r.open) alert("Not every exit completed - see the event log. The engine keeps retrying.");
    await refresh();
  }));
  $("bt-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    busy($("bt-btn"), async () => {
      $("backtest").replaceChildren(el("div", { class: "empty", text: "Downloading candles and replaying them…" }));
      try {
        renderBacktest(await api("/api/momentum/backtest", { symbol: $("bt-symbol").value, days: Number($("bt-days").value) }));
      } catch (e) {
        $("backtest").replaceChildren(el("div", { class: "empty", text: e.message }));
      }
    });
  });

  api("/api/momentum/settings").then(renderSettings).catch((e) => { $("settings-msg").className = "msg err"; $("settings-msg").textContent = e.message; });
  refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, 5000);
})();
