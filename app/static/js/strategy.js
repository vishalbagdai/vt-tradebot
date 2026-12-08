(() => {
  "use strict";
  const TRADE_TOKEN = document.querySelector('meta[name="trade-token"]').content;  // set by the server on each page load (base.html)
  const $ = (id) => document.getElementById(id);

  const store = {
    get(k) { try { return JSON.parse(localStorage.getItem(k)); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* ignore */ } },
  };
  const savedTheme = store.get("od.theme");  // shared with the options dashboard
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
  const pnlClass = (v) => v == null ? "" : v > 0 ? "pos" : v < 0 ? "neg" : "";
  const when = (iso) => iso ? new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "–";
  const strikes = (p) => `put ${p.kp_l}/${p.kp_s} · call ${p.kc_s}/${p.kc_l}`;

  async function busy(btn, fn) {
    btn.disabled = true;
    try { await fn(); } catch (e) { alert(e.message); } finally { btn.disabled = false; }
  }

  // ---------- state ----------
  let state = null;
  let settings = null;

  function renderDatabase(db) {
    const line = $("db-status");
    if (!db) { line.textContent = ""; return; }
    const pending = `${db.pending} write${db.pending === 1 ? "" : "s"} pending`;
    line.textContent = !db.enabled ? `Database: off - ${db.error}`
      : db.state === "connected" ? `Database: connected / ${pending}`
      : db.state === "connecting" ? `Database: connecting / ${pending}`
      : `Database: UNAVAILABLE / ${pending} (trading continues)`;
    if (db.failed) line.textContent += ` / ${db.failed} rejected`;
    line.title = db.error ? `MySQL trade database: ${db.error}` : "MySQL trade database (tradebot_db.py)";
    line.classList.toggle("db-warn", db.enabled && (db.state === "unavailable" || db.failed > 0));
  }

  function renderState(s) {
    state = s;
    $("stamp").textContent = `${s.mode} · ${s.market.time_et} · updated ${new Date().toLocaleTimeString()}`;
    renderDatabase(s.database);

    const banners = $("banners");
    banners.replaceChildren();
    const banner = (cls, ico, text, action) => banners.append(el("div", { class: `banner ${cls}` },
      el("span", { class: "ico", text: ico }), el("span", { text }), action || null));
    if (s.breaker) {
      const b = el("button", { class: "btn", type: "button", text: "Reset breaker" });
      b.addEventListener("click", () => busy(b, async () => {
        if (!confirm("Reset the daily loss breaker and allow new entries again?")) return;
        await api("/api/spx/reset-breaker", {}); await refresh();
      }));
      banner("err", "■", `Daily loss breaker tripped ${when(s.breaker.tripped_at)} (day P&L ${money(s.breaker.day_pnl)}). New entries are blocked; the open trade is still managed.`, b);
    }
    if (s.control.blocked_reason) banner("warn", "!", `Trade controls: ${s.control.blocked_reason}. New entries are blocked (exits still run).`);
    if (s.mode.startsWith("LIVE")) banner("warn", "!", "LIVE mode: this strategy sends real orders to Tastytrade.");
    if (!s.engine.running) banner("err", "■", "The background engine thread is not running - restart the dashboard.");

    $("engine-toggle").checked = s.engine.enabled;
    $("engine-label").textContent = s.engine.enabled ? "On" : "Off";
    $("engine-sub").textContent = s.engine.enabled
      ? "Scanning for entries and watching the open trade." : "Nothing happens automatically. Buttons below still work.";
    $("t-mode").textContent = s.mode.split(" (")[0];
    $("t-mode-sub").textContent = s.mode.includes("(") ? s.mode.slice(s.mode.indexOf("(") + 1, -1) : (s.mode.startsWith("LIVE") ? "Real orders" : "Simulated fills, no orders sent");
    $("t-market").textContent = s.market.open ? "Open" : "Closed";
    $("t-market-sub").textContent = `${s.market.time_et}${s.market.entry_window ? " · entry window" : ""}`;
    const today = $("t-today");
    today.textContent = money(s.today_realized, true);
    today.className = `value num ${pnlClass(s.today_realized)}`;
    $("t-today-sub").textContent = s.breaker ? "Breaker tripped" : "";
    const sm = s.summary;
    $("t-record").textContent = sm.closed ? money(sm.total_pnl, true) : "No trades";
    $("t-record").className = `value num ${pnlClass(sm.total_pnl)}`;
    $("t-record-sub").textContent = sm.closed ? `${sm.closed} closed · ${sm.win_rate}% wins · ${sm.stops} stopped out` : "";

    renderPosition(s.position, s.last_check);
    renderScan(s.last_scan);
    renderHistory(s.trades);
    renderEvents(s.events);
  }

  function renderPosition(p, c) {
    const box = $("position");
    $("close-btn").disabled = !p;
    $("check-btn").disabled = !p;
    if (!p) { box.replaceChildren(el("div", { class: "empty", text: "No open condor." })); return; }
    const kv = (label, value, cls = "") => el("div", {}, el("span", { text: label }), el("b", { class: `num ${cls}`, text: value }));
    const pnl = c ? c.pnl_mid : null;
    const nodes = [
      el("div", { class: "legs", text: `#${p.id} · ${p.quantity}× ${p.expiry} (${p.days_left} days left) · ${strikes(p)} · ${p.mode}` }),
      el("div", { class: "kv" },
        kv("Credit collected", money(p.max_profit)),
        kv("Max loss", money(p.max_loss)),
        kv("P&L now (mid)", c ? money(c.pnl_mid, true) : "not checked yet", pnlClass(pnl)),
        kv("If closed now (worst case)", c ? money(c.pnl_worst, true) : "–", c ? pnlClass(c.pnl_worst) : ""),
        kv("Profit target", money(p.target_pnl, true), "pos"),
        kv("Stop loss", p.stop_amount ? money(-p.stop_amount) : "Off", p.stop_amount ? "neg" : ""),
      ),
    ];
    const lo = p.stop_amount ? -p.stop_amount : -p.max_loss;
    const hi = p.target_pnl;
    const pct = (v) => Math.max(0, Math.min(100, (v - lo) / (hi - lo) * 100));
    const bar = el("div", { class: "bar" }, el("div", { class: "zero", style: `left:${pct(0)}%` }));
    if (pnl != null) bar.append(el("div", { class: "mark", style: `left:${pct(pnl)}%`, title: `P&L ${money(pnl, true)}` }));
    nodes.push(el("div", { class: "ruler", role: "img", "aria-label": `P&L ${money(pnl, true)} between stop ${money(lo)} and target ${money(hi, true)}` },
      bar,
      el("div", { class: "ends" },
        el("span", { class: "neg", text: `${p.stop_amount ? "Stop" : "Max loss"} ${money(lo)}` }),
        el("span", { class: "pos", text: `Target ${money(hi, true)}` }))));
    if (c) {
      let note = `Last check ${when(c.at)} · prices from ${c.source}`;
      if (c.stop_breached) note += ` · stop breached (${c.breaches} check${c.breaches > 1 ? "s" : ""}) - closing if it holds`;
      nodes.push(el("div", { class: "note", text: note }));
    }
    box.replaceChildren(...nodes);
  }

  function renderScan(r) {
    const box = $("scan");
    if (!r) { box.replaceChildren(el("div", { class: "empty", text: "No scan yet. Press Preview scan to run the checklist without trading." })); return; }
    const list = el("ul", { class: "checks" });
    for (const c of r.checks) {
      list.append(el("li", {},
        el("span", { class: `badge ${c.ok ? "ok" : "bad"}`, text: c.ok ? "PASS" : "FAIL" }),
        el("div", {}, el("div", { class: "name", text: c.name }), el("div", { class: "detail", text: c.detail }))));
    }
    const nodes = [
      el("p", { class: "decision", text: r.decision }),
      el("div", { class: "note", text: `${r.execute ? "Scan" : "Preview"} at ${when(r.at)} · ${r.mode}` }),
    ];
    if (r.checks.length) nodes.push(el("div", { style: "margin-top:8px" }, list));
    const c = r.candidate;
    if (c && c.stop_amount != null) {
      nodes.push(el("div", { class: "note", style: "margin-top:8px",
        text: `Stop loss for this trade would be ${money(-c.stop_amount)} (breakevens ${c.breakeven_put} / ${c.breakeven_call}).` }));
    }
    box.replaceChildren(...nodes);
  }

  function renderHistory(rows) {
    const box = $("history");
    if (!rows.length) { box.replaceChildren(el("div", { class: "empty", text: "No closed trades yet." })); return; }
    const head = el("tr", {}, ...["#", "Opened", "Closed", "Expiry", "Strikes", "Qty", "Credit", "Exit", "Reason", "P&L", "Mode"]
      .map((h, i) => el("th", { class: [5, 6, 7, 9].includes(i) ? "r" : "", text: h })));
    const body = rows.map((t) => el("tr", {},
      el("td", { text: t.id }), el("td", { text: when(t.opened_at) }), el("td", { text: when(t.closed_at) }),
      el("td", { text: t.expiry }), el("td", { text: strikes(t) }), el("td", { class: "r num", text: t.quantity }),
      el("td", { class: "r num", text: money(t.entry_credit * 100 * t.quantity) }),
      el("td", { class: "r num", text: money(t.exit_debit * 100 * t.quantity) }),
      el("td", { text: t.exit_reason }),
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
    try { renderState(await api("/api/spx/state")); }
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

  async function saveSettings(values, msgOk) {
    const msg = $("settings-msg");
    const live = values.SPX_LIVE === true && settings.values.SPX_LIVE !== true;
    if (live && !confirm("Turn on LIVE orders? With DRY_RUN=false in .env the strategy will send real orders to Tastytrade.")) return false;
    try {
      renderSettings(await api("/api/spx/settings", { values }));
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
  $("revert-btn").addEventListener("click", () => { renderSettings(settings); $("settings-msg").textContent = ""; });
  $("reset-btn").addEventListener("click", () => busy($("reset-btn"), async () => {
    if (!confirm("Remove every change made on this page and go back to the config.py defaults?")) return;
    renderSettings(await api("/api/spx/settings/reset", {}));
    $("settings-msg").className = "msg ok"; $("settings-msg").textContent = "Reset to config.py defaults.";
    await refresh();
  }));

  $("engine-toggle").addEventListener("change", async (ev) => {
    const on = ev.target.checked;
    ev.target.disabled = true;
    const ok = await saveSettings({ SPX_ENGINE_ENABLED: on }, `Automatic trading turned ${on ? "on" : "off"}.`);
    if (!ok) ev.target.checked = !on;
    ev.target.disabled = false;
  });

  // ---------- actions ----------
  $("preview-btn").addEventListener("click", () => busy($("preview-btn"), async () => {
    $("scan").replaceChildren(el("div", { class: "empty", text: "Running the checklist… (downloads the option chain, a few seconds)" }));
    renderScan(await api("/api/spx/scan", { execute: false }));
  }));
  $("trade-btn").addEventListener("click", () => busy($("trade-btn"), async () => {
    const mode = state ? state.mode : "";
    if (!confirm(`Run the checklist and open a condor now if every check passes?\n\nMode: ${mode}`)) return;
    $("scan").replaceChildren(el("div", { class: "empty", text: "Running the checklist…" }));
    renderScan(await api("/api/spx/scan", { execute: true, confirm: true }));
    await refresh();
  }));
  $("check-btn").addEventListener("click", () => busy($("check-btn"), async () => {
    await api("/api/spx/check", {}); await refresh();
  }));
  $("close-btn").addEventListener("click", () => busy($("close-btn"), async () => {
    if (!confirm(`Close the open condor now at the current worst-case price?\n\nMode: ${state ? state.mode : ""}`)) return;
    const r = await api("/api/spx/close", { confirm: true });
    if (!r.closed) alert("The closing order did not complete - see the event log.");
    await refresh();
  }));

  api("/api/spx/settings").then(renderSettings).catch((e) => { $("settings-msg").className = "msg err"; $("settings-msg").textContent = e.message; });
  refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, 10000);
})();
