(() => {
  "use strict";

  // ---------- storage (per-viewer convenience only) ----------
  const store = {
    get(k) { try { return JSON.parse(localStorage.getItem(k)); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* ignore */ } },
  };

  // ---------- theme ----------
  const themeBtn = document.getElementById("theme-btn");
  const savedTheme = store.get("od.theme");
  if (savedTheme) document.documentElement.dataset.theme = savedTheme;
  themeBtn.addEventListener("click", () => {
    const dark = document.documentElement.dataset.theme
      ? document.documentElement.dataset.theme === "dark"
      : matchMedia("(prefers-color-scheme: dark)").matches;
    const next = dark ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    store.set("od.theme", next);
    if (lastReport) render(lastReport);
  });

  // ---------- helpers ----------
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const isNum = (v) => typeof v === "number" && isFinite(v);
  const NA = '<span style="color:var(--muted)">N/A</span>';
  const pct = (v, d = 2) => isNum(v) ? (v * 100).toFixed(d) + "%" : NA;
  const fix = (v, d = 2) => isNum(v) ? v.toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d }) : NA;
  const int = (v) => isNum(v) ? Math.round(v).toLocaleString() : NA;
  const compact = (v) => isNum(v) ? new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 }).format(v) : NA;
  const money = (v) => (v < 0 ? "-$" : "$") + Math.abs(v).toLocaleString(undefined, { maximumFractionDigits: 0 });
  const plainPct =(v, d = 1) => isNum(v) ? (v * 100).toFixed(d) + "%" : "–";
  const fmtDate = (s) => {
    if (!s) return "–";
    const d = new Date(String(s).length === 10 ? s + "T00:00:00" : String(s).replace(" ", "T"));
    if (isNaN(d)) return esc(s);
    const hasTime = String(s).length > 10;
    return d.toLocaleString(undefined, hasTime
      ? { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }
      : { month: "short", day: "numeric", year: "numeric" });
  };
  const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const SVGNS = "http://www.w3.org/2000/svg";
  const svgEl = (tag, attrs = {}, parent) => {
    const el = document.createElementNS(SVGNS, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
    if (parent) parent.appendChild(el);
    return el;
  };

  function niceTicks(min, max, count = 5) {
    if (min === max) { min -= 1; max += 1; }
    const span = max - min;
    const step0 = span / count;
    const mag = Math.pow(10, Math.floor(Math.log10(step0)));
    const norm = step0 / mag;
    const step = (norm < 1.5 ? 1 : norm < 3 ? 2 : norm < 7 ? 5 : 10) * mag;
    const lo = Math.floor(min / step) * step, hi = Math.ceil(max / step) * step;
    const ticks = [];
    for (let v = lo; v <= hi + step / 2; v += step) ticks.push(+v.toFixed(10));
    return { lo, hi, ticks };
  }

  // ---------- line chart (crosshair + tooltip) ----------
  function lineChart(host, opts) {
    host.innerHTML = "";
    const series = opts.series.filter((s) => s.points.length);
    if (!series.length) { host.innerHTML = '<div class="empty">No data</div>'; return; }
    const W = Math.max(280, host.clientWidth), H = opts.height || 260;
    const m = { t: 14, r: opts.directLabels ? 54 : 16, b: 26, l: 44 };
    const iw = W - m.l - m.r, ih = H - m.t - m.b;

    const xs = series.flatMap((s) => s.points.map((p) => p.x));
    const ys = series.flatMap((s) => s.points.map((p) => p.y)).concat((opts.yRefs || []).map((r) => r.value));
    const xMin = Math.min(...xs), xMax = Math.max(...xs);
    const yt = niceTicks(Math.min(...ys), Math.max(...ys), 4);
    const x = (v) => m.l + (xMax === xMin ? iw / 2 : ((v - xMin) / (xMax - xMin)) * iw);
    const y = (v) => m.t + ih - ((v - yt.lo) / (yt.hi - yt.lo)) * ih;

    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img", "aria-label": opts.ariaLabel || "" }, host);
    yt.ticks.forEach((t, i) => {
      svgEl("line", { x1: m.l, x2: m.l + iw, y1: y(t), y2: y(t), class: i === 0 ? "baseline" : "gridline" }, svg);
      const lbl = svgEl("text", { x: m.l - 8, y: y(t) + 4, "text-anchor": "end", class: "tick num" }, svg);
      lbl.textContent = opts.yFmt(t);
    });
    opts.xTicks(xMin, xMax).forEach((t) => {
      const lbl = svgEl("text", { x: x(t.value), y: H - 6, "text-anchor": "middle", class: "tick num" }, svg);
      lbl.textContent = t.label;
    });

    (opts.yRefs || []).forEach((r) => {
      svgEl("line", { x1: m.l, x2: m.l + iw, y1: y(r.value), y2: y(r.value), class: "ref" }, svg);
      const t = svgEl("text", { x: m.l + iw - 4, y: y(r.value) + 15, "text-anchor": "end", class: "ref-label" }, svg);
      t.textContent = r.label;
    });
    (opts.xRefs || []).forEach((r) => {
      if (r.value < xMin || r.value > xMax) return;
      svgEl("line", { x1: x(r.value), x2: x(r.value), y1: m.t, y2: m.t + ih, class: "ref" }, svg);
      const t = svgEl("text", { x: x(r.value) + 5, y: m.t + 10, class: "ref-label" }, svg);
      t.textContent = r.label;
    });

    series.forEach((s) => {
      const d = s.points.map((p, i) => `${i ? "L" : "M"}${x(p.x).toFixed(1)},${y(p.y).toFixed(1)}`).join("");
      svgEl("path", { d, fill: "none", stroke: s.color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }, svg);
      if (opts.directLabels) {
        const last = s.points[s.points.length - 1];
        const t = svgEl("text", { x: x(last.x) + 6, y: y(last.y) + 4, class: "direct" }, svg);
        t.textContent = s.name;
      }
    });

    // hover layer
    const xl = svgEl("line", { y1: m.t, y2: m.t + ih, class: "xhair", visibility: "hidden" }, svg);
    const dots = series.map((s) => svgEl("circle", { r: 4.5, fill: s.color, stroke: cssVar("--surface"), "stroke-width": 2, visibility: "hidden" }, svg));
    const tip = document.createElement("div");
    tip.className = "tip";
    host.appendChild(tip);
    const hit = svgEl("rect", { x: m.l, y: m.t, width: iw, height: ih, fill: "transparent" }, svg);

    const nearest = (pts, xv) => {
      let best = null, bd = Infinity;
      for (const p of pts) { const d = Math.abs(p.x - xv); if (d < bd) { bd = d; best = p; } }
      return best;
    };
    const move = (ev) => {
      const rect = svg.getBoundingClientRect();
      const px = ((ev.clientX - rect.left) / rect.width) * W;
      const xv = xMin + ((px - m.l) / iw) * (xMax - xMin);
      const anchor = nearest(series[0].points.length >= (series[1]?.points.length || 0) ? series[0].points : series[1].points, xv);
      if (!anchor) return;
      xl.setAttribute("x1", x(anchor.x)); xl.setAttribute("x2", x(anchor.x)); xl.setAttribute("visibility", "visible");
      let rows = "";
      series.forEach((s, i) => {
        const p = s.points.find((q) => q.x === anchor.x);
        if (p) {
          dots[i].setAttribute("cx", x(p.x)); dots[i].setAttribute("cy", y(p.y)); dots[i].setAttribute("visibility", "visible");
          rows += `<div class="t-row"><span><i class="sw" style="background:${s.color}"></i>${esc(s.name)}</span><b class="num">${opts.tipFmt(p.y)}</b></div>`;
        } else dots[i].setAttribute("visibility", "hidden");
      });
      tip.innerHTML = `<div class="t-head">${esc(opts.xTipFmt(anchor.x))}</div>${rows}`;
      const hostRect = host.getBoundingClientRect();
      const left = (x(anchor.x) / W) * hostRect.width;
      const tw = tip.offsetWidth;
      tip.style.left = Math.min(Math.max(0, left + 12), hostRect.width - tw) + "px";
      if (left + 12 + tw > hostRect.width) tip.style.left = Math.max(0, left - tw - 12) + "px";
      tip.style.top = "8px";
      tip.style.opacity = 1;
    };
    const leave = () => {
      tip.style.opacity = 0; xl.setAttribute("visibility", "hidden");
      dots.forEach((d) => d.setAttribute("visibility", "hidden"));
    };
    hit.addEventListener("pointermove", move);
    hit.addEventListener("pointerleave", leave);
  }

  // ---------- bar chart (per-bar tooltip) ----------
  function barChart(host, opts) {
    host.innerHTML = "";
    const data = opts.data;
    if (!data.length) { host.innerHTML = '<div class="empty">No data</div>'; return; }
    const W = Math.max(280, host.clientWidth), H = opts.height || 220;
    const m = { t: 14, r: 12, b: 26, l: 44 };
    const iw = W - m.l - m.r, ih = H - m.t - m.b;
    const yt = niceTicks(0, Math.max(...data.map((d) => d.value), opts.ref?.value || 0), 4);
    const y = (v) => m.t + ih - (v / yt.hi) * ih;
    const band = iw / data.length;
    const bw = Math.max(4, Math.min(44, band - 2 - band * 0.3));

    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img", "aria-label": opts.ariaLabel || "" }, host);
    yt.ticks.forEach((t, i) => {
      svgEl("line", { x1: m.l, x2: m.l + iw, y1: y(t), y2: y(t), class: i === 0 ? "baseline" : "gridline" }, svg);
      const lbl = svgEl("text", { x: m.l - 8, y: y(t) + 4, "text-anchor": "end", class: "tick num" }, svg);
      lbl.textContent = opts.yFmt(t);
    });
    const tip = document.createElement("div");
    tip.className = "tip";
    host.appendChild(tip);

    data.forEach((d, i) => {
      const cx = m.l + band * i + band / 2;
      const x0 = cx - bw / 2, y0 = y(d.value), h = m.t + ih - y0, r = Math.min(4, bw / 2, h);
      svgEl("path", {
        d: `M${x0},${m.t + ih}V${y0 + r}Q${x0},${y0} ${x0 + r},${y0}H${x0 + bw - r}Q${x0 + bw},${y0} ${x0 + bw},${y0 + r}V${m.t + ih}Z`,
        fill: opts.color,
      }, svg);
      if (data.length <= 14 || i % Math.ceil(data.length / 7) === 0) {
        const lbl = svgEl("text", { x: cx, y: H - 6, "text-anchor": "middle", class: "tick num" }, svg);
        lbl.textContent = d.label;
      }
      const hit = svgEl("rect", { x: m.l + band * i, y: m.t, width: band, height: ih, fill: "transparent" }, svg);
      hit.addEventListener("pointerenter", () => {
        tip.innerHTML = opts.tip(d);
        const hostRect = host.getBoundingClientRect();
        const left = (cx / W) * hostRect.width;
        tip.style.opacity = 1;
        tip.style.left = Math.min(Math.max(0, left - tip.offsetWidth / 2), hostRect.width - tip.offsetWidth) + "px";
        tip.style.top = "0px";
      });
      hit.addEventListener("pointerleave", () => { tip.style.opacity = 0; });
    });

    if (opts.ref) {
      svgEl("line", { x1: m.l, x2: m.l + iw, y1: y(opts.ref.value), y2: y(opts.ref.value), class: "ref", "pointer-events": "none" }, svg);
      const t = svgEl("text", { x: m.l + iw - 4, y: y(opts.ref.value) - 5, "text-anchor": "end", class: "ref-label" }, svg);
      t.textContent = opts.ref.label;
    }
  }

  // ---------- rendering ----------
  let lastReport = null;

  function tile(label, value, sub, meter) {
    const bar = isNum(meter) ? `<div class="meter" aria-hidden="true"><span style="width:${Math.max(0, Math.min(100, meter))}%"></span></div>` : "";
    return `<div class="tile"><div class="label">${label}</div><div class="value num">${value}</div>${bar}<div class="sub">${sub}</div></div>`;
  }

  function render(rep) {
    lastReport = rep;
    const cfg = rep.config, cur = rep.current_iv, hist = rep.history, rank = rep.rank,
          g = rep.greeks, chain = rep.chain, smile = rep.smile, dark = rep.dark_pool;
    document.title = `${cfg.symbol} Options Dashboard`;
    $("title").textContent = `${cfg.symbol} Options Dashboard`;
    $("stamp").textContent = `Updated ${new Date(rep.generated_at).toLocaleString()} · target ${cfg.target_dte} DTE`;

    // freshness banner
    const banners = [];
    const fresh = rep.freshness?.sources || [];
    if (fresh.length) {
      const list = fresh.map((f) => `<span>${esc(f.source)}: <b>${fmtDate(f.as_of)}</b></span>`).join("");
      banners.push(rep.freshness.mismatch
        ? `<div class="banner warn" role="status"><span class="ico">⚠</span><div><b>Sources are from different trading days.</b> Values from a stale source describe an earlier session.<div class="fresh-list">${list}</div></div></div>`
        : `<div class="banner"><span class="ico" style="color:var(--good-ink)">✓</span><div>Live sources are from the same trading day.<div class="fresh-list">${list}</div></div></div>`);
    }
    $("banners").innerHTML = banners.join("");

    const tastyNote = g && g.source !== "TastyTrade" ? `${esc(g.source)} · TastyTrade needs login` : esc(g?.source || "");
    const spot = cur?.spot ?? g?.spot;
    const kpis = [
      tile("Current IV", cur ? pct(cur.value) : NA,
        cur ? `ATM ${fix(cur.strike, cur.strike % 1 ? 2 : 0)} call · exp ${esc(cur.expiry)} · ${esc(cur.source)}` : "Unavailable"),
      tile("IV Rank", rank && isNum(rank.iv_rank) ? rank.iv_rank.toFixed(1) : NA,
        rank ? esc(rank.basis) : "No IV history for this symbol", rank?.iv_rank),
      tile("IV Percentile", rank && isNum(rank.iv_percentile) ? rank.iv_percentile.toFixed(1) + "%" : NA,
        rank ? `Share of the last ${hist.days} sessions below ${plainPct(rank.value)}` : "No IV history for this symbol", rank?.iv_percentile),
      tile("Spot", isNum(spot) ? fix(spot) : NA, cur ? `${esc(cfg.yahoo)} · ${esc(cur.source)}` : esc(g?.source || "")),
      tile("ATM IV (TastyTrade)", g ? pct(g.iv) : NA, g ? tastyNote : "Unavailable"),
      tile("Dark pool (latest week)", dark ? compact(dark.shares) : NA,
        dark ? `${esc(dark.symbol)}${dark.is_proxy ? " (proxy)" : ""} · week of ${fmtDate(dark.week_start)}` : "Unavailable"),
    ];

    const greekCard = g ? `
      <div class="greeks">
        <div class="greek"><div class="g-name">Delta</div><div class="g-val num">${fix(g.delta, 4)}</div><div class="g-help">Option $ change per $1 move</div></div>
        <div class="greek"><div class="g-name">Gamma</div><div class="g-val num">${fix(g.gamma, 5)}</div><div class="g-help">Delta change per $1 move</div></div>
        <div class="greek"><div class="g-name">Theta</div><div class="g-val num">${fix(g.theta, 4)}</div><div class="g-help">${isNum(g.theta) ? money(g.theta * 100) + " / contract / day" : "Decay per day"}</div></div>
        <div class="greek"><div class="g-name">Vega</div><div class="g-val num">${fix(g.vega, 4)}</div><div class="g-help">${isNum(g.vega) ? money(g.vega * 100) + " / contract per 1 vol pt" : "Per 1 vol point"}</div></div>
      </div>
      <dl class="kv num">
        <dt>Contract</dt><dd>${esc(g.contract)}</dd>
        <dt>Strike · expiry</dt><dd>${fix(g.strike, g.strike % 1 ? 2 : 0)} · ${esc(g.expiry)}${isNum(g.dte) ? ` (${g.dte}d)` : ""}</dd>
        <dt>Bid / Ask</dt><dd>${fix(g.bid)} / ${fix(g.ask)}</dd>
        <dt>ATM IV</dt><dd>${pct(g.iv)}</dd>
        <dt>IV30 (CBOE)</dt><dd>${isNum(g.iv30) ? g.iv30.toFixed(2) + "%" : NA}</dd>
        <dt>Rho</dt><dd>${fix(g.rho, 4)}</dd>
        <dt>Chain spot</dt><dd>${fix(g.cboe_spot ?? g.spot)}</dd>
      </dl>
      <div class="footnote">Source: ${esc(g.source)}${g.as_of ? ` · as of ${fmtDate(g.as_of)}` : ""}. Greeks are per share; one contract = 100 shares.</div>`
      : '<div class="empty">Greeks unavailable - see Sources below.</div>';

    const histSub = hist
      ? `${esc(hist.source)} · ${hist.days} sessions · range ${plainPct(hist.min)}–${plainPct(hist.max)}`
      : "No IV history available for this symbol";

    const darkSub = dark
      ? `${esc(dark.source)} · ${esc(dark.symbol)}${dark.is_proxy ? ` (proxy - ${esc(cfg.symbol)} doesn't trade on ATSs)` : ""} · ${int(dark.trades)} trades in the latest week`
      : "Unavailable";

    let chainHtml = '<div class="empty">Option chain unavailable - see Sources below.</div>';
    if (chain && chain.rows.length) {
      const sd = chain.atm_strike % 1 ? 2 : 0;
      const body = chain.rows.map((r) => {
        const cls = [r.strike === chain.atm_strike ? "atm" : "", r.strike < chain.spot ? "itm-call" : "", r.strike > chain.spot ? "itm-put" : ""].join(" ");
        return `<tr class="${cls}">
          <td class="c">${int(r.call_oi)}</td><td class="c">${int(r.call_volume)}</td>
          <td class="c">${pxBtn(r.call_symbol, "Sell to Open", r.call_bid, r)}</td><td class="c">${pxBtn(r.call_symbol, "Buy to Open", r.call_ask, r)}</td>
          <td class="c">${pct(r.call_iv)}</td><td class="c">${fix(r.call_delta, 3)}</td>
          <td class="c">${fix(r.call_gamma, 4)}</td><td class="c">${fix(r.call_theta, 3)}</td><td class="c">${fix(r.call_vega, 3)}</td>
          <td class="strike">${fix(r.strike, sd)}</td>
          <td class="p">${fix(r.put_vega, 3)}</td><td class="p">${fix(r.put_theta, 3)}</td><td class="p">${fix(r.put_gamma, 4)}</td>
          <td class="p">${fix(r.put_delta, 3)}</td><td class="p">${pct(r.put_iv)}</td>
          <td class="p">${pxBtn(r.put_symbol, "Sell to Open", r.put_bid, r)}</td><td class="p">${pxBtn(r.put_symbol, "Buy to Open", r.put_ask, r)}</td>
          <td class="p">${int(r.put_volume)}</td><td class="p">${int(r.put_oi)}</td></tr>`;
      }).join("");
      chainHtml = `<div class="table-wrap"><table class="chain num">
        <thead>
          <tr class="group"><th colspan="9">Calls</th><th class="strike"></th><th colspan="9">Puts</th></tr>
          <tr><th>OI</th><th>Vol</th><th>Bid</th><th>Ask</th><th>IV</th><th>Delta</th><th>Gamma</th><th>Theta</th><th>Vega</th>
              <th class="strike">Strike</th>
              <th>Vega</th><th>Theta</th><th>Gamma</th><th>Delta</th><th>IV</th><th>Bid</th><th>Ask</th><th>Vol</th><th>OI</th></tr>
        </thead><tbody>${body}</tbody></table></div>`;
    }

    const levelLabel = { ok: "OK", fallback: "Fallback", failed: "Failed", info: "Info" };
    const levelIcon = { ok: "✓", fallback: "↺", failed: "✕", info: "i" };
    const sources = (rep.notes || []).map((n) => `
      <li><span class="chip ${esc(n.level)}"><span class="dot"></span>${levelIcon[n.level] || ""} ${levelLabel[n.level] || esc(n.level)}</span>
      <span class="src">${esc(n.source)}</span><span class="msg">${esc(n.message)}</span></li>`).join("");

    $("content").innerHTML = `
      <section class="kpis">${kpis.join("")}</section>
      <section class="grid">
        <div class="card span-8">
          <div class="card-head"><div><h2>1-year IV history</h2><div class="desc">${histSub}</div></div>
            ${hist ? `<div class="legend"><span><i style="background:var(--series-1)"></i>${esc(hist.index || "IV")}</span>${rank && isNum(rank.value) ? '<span><i class="dash"></i>Now</span>' : ""}</div>` : ""}</div>
          <div class="chart" id="hist-chart"></div>
        </div>
        <div class="card span-4">
          <div class="card-head"><div><h2>ATM option Greeks</h2><div class="desc">Call nearest ${esc(cfg.target_dte)} days to expiry</div></div></div>
          ${greekCard}
        </div>
        <div class="card">
          <div class="card-head"><div><h2>Price &amp; RSI (14)</h2><div class="desc" id="rsiDesc">${esc(TF_LABELS[rsiTf])} candles, EMAs and RSI (14) · ${esc(cfg.symbol)}</div></div>
            <div class="card-tools">
              <div class="seg" role="group" aria-label="Timeframe">${Object.entries(TF_SHORT).map(([tf, label]) =>
                `<button type="button" data-tf="${tf}" aria-pressed="${tf === rsiTf}" title="${TF_LABELS[tf]}">${label}</button>`).join("")}</div>
              <div class="toggles" role="group" aria-label="Chart layers">${layerToggles()}</div>
            </div></div>
          <div style="position: relative; width: 100%; height: 260px;"><canvas id="priceChart" role="img" aria-label="Daily closing price over the last year"></canvas></div>
          <div id="rsiWrap" style="position: relative; width: 100%; height: 170px; margin-top: 6px;${layers.rsi ? "" : " display: none;"}"><canvas id="rsiChart" role="img" aria-label="RSI over the last year"></canvas></div>
          <div class="footnote" id="rsiStatus"></div>
        </div>
        <div class="card span-6">
          <div class="card-head"><div><h2>Volatility smile</h2><div class="desc">${smile ? `IV by strike, ±10% of spot · exp ${esc(smile.expiry)}` : "Unavailable"}</div></div>
            ${smile ? '<div class="legend"><span><i style="background:var(--series-1)"></i>Calls</span><span><i style="background:var(--series-2)"></i>Puts</span></div>' : ""}</div>
          <div class="chart" id="smile-chart"></div>
        </div>
        <div class="card span-6">
          <div class="card-head"><div><h2>Dark pool (ATS) volume</h2><div class="desc">${darkSub}</div></div></div>
          <div class="chart" id="dark-chart"></div>
        </div>
        <div class="card">
          <div class="card-head"><div><h2>Option chain near the money</h2>
            <div class="desc">${chain ? `Expiry ${esc(chain.expiry)} (${chain.dte}d) · spot ${fix(chain.spot)} · shaded cells are in the money · CBOE delayed quotes` : "Unavailable"}</div></div></div>
          ${chain ? '<div class="hint" style="margin:-4px 0 10px"><b>To trade:</b> click a blue <b>Ask</b> to buy or a blue <b>Bid</b> to sell - the leg is added to the order ticket below.</div>' : ""}
          ${chainHtml}
        </div>
        <div id="trade-slot" style="display:contents"></div>
        <div class="card">
          <div class="card-head"><div><h2>Sources</h2><div class="desc">What each free endpoint returned on this run</div></div></div>
          <ul class="sources">${sources}</ul>
        </div>
      </section>`;

    $("trade-slot").replaceWith(tradeCard);
    markTicketCells();
    drawCharts();
    loadRSI(cfg.symbol);
  }

  function pxBtn(sym, action, px, row) {
    if (!sym || !isNum(px)) return fix(px);
    const side = sym === row.call_symbol ? "call" : "put";
    return `<button type="button" class="px" data-sym="${esc(sym)}" data-action="${action}"
      data-bid="${row[side + "_bid"] ?? ""}" data-ask="${row[side + "_ask"] ?? ""}"
      title="${action === "Buy to Open" ? "Buy" : "Sell"} ${esc(sym)}">${fix(px)}</button>`;
  }

  function drawCharts() {
    const rep = lastReport;
    if (!rep) return;
    const hist = rep.history, rank = rep.rank, smile = rep.smile, dark = rep.dark_pool;
    const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

    if (hist && $("hist-chart")) {
      const pts = hist.points.filter((p) => isNum(p.value)).map((p) => ({ x: Date.parse(p.date + "T00:00:00"), y: p.value }));
      lineChart($("hist-chart"), {
        ariaLabel: `${hist.index || "IV"} over the last year`,
        series: [{ name: hist.index || "IV", color: cssVar("--series-1"), points: pts }],
        yRefs: rank && isNum(rank.value) ? [{ value: rank.value, label: `Now ${plainPct(rank.value)}` }] : [],
        yFmt: (v) => (v * 100).toFixed(0) + "%",
        tipFmt: (v) => (v * 100).toFixed(2) + "%",
        xTipFmt: (v) => new Date(v).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" }),
        xTicks: (lo, hi) => {
          const out = [], d = new Date(lo); d.setDate(1); d.setMonth(d.getMonth() + 1);
          const stepM = $("hist-chart").clientWidth < 520 ? 3 : 2;
          while (d.getTime() <= hi) {
            out.push({ value: d.getTime(), label: `${months[d.getMonth()]}${d.getMonth() === 0 ? " " + String(d.getFullYear()).slice(2) : ""}` });
            d.setMonth(d.getMonth() + stepM);
          }
          return out;
        },
        height: 260,
      });
    } else if ($("hist-chart")) $("hist-chart").innerHTML = '<div class="empty">IV Rank and IV Percentile need a history source. Pick an IV-history index under Advanced.</div>';

    if (smile && $("smile-chart")) {
      const calls = smile.points.filter((p) => isNum(p.call_iv)).map((p) => ({ x: p.strike, y: p.call_iv }));
      const puts = smile.points.filter((p) => isNum(p.put_iv)).map((p) => ({ x: p.strike, y: p.put_iv }));
      const sd = smile.spot >= 1000 ? 0 : 2;
      lineChart($("smile-chart"), {
        ariaLabel: "Implied volatility by strike for calls and puts",
        series: [
          { name: "Calls", color: cssVar("--series-1"), points: calls },
          { name: "Puts", color: cssVar("--series-2"), points: puts },
        ],
        xRefs: [{ value: smile.spot, label: `Spot ${smile.spot.toLocaleString(undefined, { maximumFractionDigits: sd })}` }],
        directLabels: true,
        yFmt: (v) => (v * 100).toFixed(0) + "%",
        tipFmt: (v) => (v * 100).toFixed(2) + "%",
        xTipFmt: (v) => "Strike " + v.toLocaleString(undefined, { maximumFractionDigits: 2 }),
        xTicks: (lo, hi) => niceTicks(lo, hi, 5).ticks.filter((t) => t >= lo && t <= hi)
          .map((t) => ({ value: t, label: t.toLocaleString(undefined, { maximumFractionDigits: 2 }) })),
        height: 240,
      });
    } else if ($("smile-chart")) $("smile-chart").innerHTML = '<div class="empty">Unavailable</div>';

    if (dark && $("dark-chart")) {
      barChart($("dark-chart"), {
        ariaLabel: `Weekly ATS share volume for ${dark.symbol}`,
        data: dark.weeks.map((w) => ({ ...w, value: w.shares,
          label: new Date(w.week + "T00:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric" }) })),
        color: cssVar("--series-1"),
        ref: { value: dark.avg_shares, label: `Avg ${compact(dark.avg_shares)}` },
        yFmt: (v) => new Intl.NumberFormat(undefined, { notation: "compact" }).format(v),
        tip: (d) => `<div class="t-head">Week of ${fmtDate(d.week)}</div>
          <div class="t-row"><span>Shares</span><b class="num">${d.shares.toLocaleString()}</b></div>
          <div class="t-row"><span>Trades</span><b class="num">${d.trades.toLocaleString()}</b></div>`,
        height: 240,
      });
    } else if ($("dark-chart")) $("dark-chart").innerHTML = '<div class="empty">Unavailable</div>';
  }

  // ---------- Price + RSI (from /api/rsi, drawn with Chart.js) ----------
  // Two stacked charts sharing the same x-axis; hovering either draws a crosshair on both.
  let priceChart = null, rsiChart = null, rsiSeq = 0, hoverIdx = null;
  const Y_AXIS_WIDTH = 64;  // fixed so both plot areas start at the same x and the bars line up
  const TF_SHORT = { "4h": "4H", "12h": "12H", D: "D", W: "W", M: "M" };
  const TF_LABELS = { "4h": "4-hour", "12h": "12-hour", D: "Daily", W: "Weekly", M: "Monthly" };
  let rsiTf = TF_SHORT[store.get("od.rsiTf")] ? store.get("od.rsiTf") : "D";
  const rsiCache = new Map();  // "SYMBOL|tf" -> { data, at }; refetched after RSI_TTL_MS
  const RSI_TTL_MS = 5 * 60 * 1000;

  // Chart layers the viewer can switch on and off; the toggle chips double as the legend.
  const EMA_PERIODS = [20, 50, 100, 200];
  const LAYERS = [
    { key: "candles", label: "Candles", swatch: '<i class="box" style="background:var(--good)"></i><i class="box" style="background:var(--critical)"></i>' },
    ...EMA_PERIODS.map((p) => ({ key: `ema${p}`, label: `${p} EMA`, swatch: `<i style="background:var(--ema${p})"></i>` })),
    { key: "markers", label: "RSI signals", swatch: '<span class="tri" style="color:var(--critical)">▼</span><span class="tri" style="color:var(--good)">▲</span>',
      title: "▼ above the candle when RSI ≥ 70, ▲ below it when RSI ≤ 30" },
    { key: "rsi", label: "RSI panel", swatch: '<i style="background:var(--rsi)"></i>' },
  ];
  const layers = Object.fromEntries(LAYERS.map((l) => [l.key, true]));
  Object.assign(layers, store.get("od.layers") || {});
  const layerToggles = () => LAYERS.map((l) =>
    `<button type="button" class="tog" data-layer="${l.key}" aria-pressed="${!!layers[l.key]}" title="${esc(l.title || `Show or hide ${l.label}`)}">${l.swatch}${esc(l.label)}</button>`).join("");

  document.addEventListener("click", (e) => {
    const tfBtn = e.target.closest(".seg [data-tf]");
    if (tfBtn && tfBtn.dataset.tf !== rsiTf && lastReport) {
      rsiTf = tfBtn.dataset.tf;
      store.set("od.rsiTf", rsiTf);
      for (const b of tfBtn.parentElement.children) b.setAttribute("aria-pressed", String(b === tfBtn));
      loadRSI(lastReport.config.symbol);
      return;
    }
    const layerBtn = e.target.closest(".tog[data-layer]");
    if (layerBtn) {
      const key = layerBtn.dataset.layer;
      layers[key] = !layers[key];
      store.set("od.layers", layers);
      layerBtn.setAttribute("aria-pressed", String(layers[key]));
      applyLayers();
    }
  });

  function applyLayers() {
    if ($("rsiWrap")) $("rsiWrap").style.display = layers.rsi ? "" : "none";
    if (!priceChart) return;
    for (const ds of priceChart.data.datasets) ds.hidden = !layers[ds.layer];
    // With the RSI panel hidden the price chart carries the date axis itself.
    priceChart.options.scales.x.ticks.display = !layers.rsi;
    priceChart.update("none");
  }

  async function loadRSI(symbol) {
    const seq = ++rsiSeq, tf = rsiTf, key = `${symbol}|${tf}`;
    try {
      let hit = rsiCache.get(key);
      if (!hit || Date.now() - hit.at > RSI_TTL_MS) {
        if ($("rsiStatus")) $("rsiStatus").textContent = `Loading ${TF_LABELS[tf].toLowerCase()} price and RSI…`;
        const res = await fetch(`/api/rsi?symbol=${encodeURIComponent(symbol)}&tf=${encodeURIComponent(tf)}`);
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
        if (!data.rsi || !data.rsi.length) throw new Error(`No RSI data for ${symbol}.`);
        hit = { data, at: Date.now() };
        rsiCache.set(key, hit);
      }
      if (seq !== rsiSeq) return;  // a newer request started while this one was fetching
      drawPriceRSI(hit.data, tf);
      describeSources(hit.data, tf, symbol);
    } catch (err) {
      if (seq !== rsiSeq) return;
      destroyPriceRSI();
      if ($("rsiStatus")) $("rsiStatus").textContent = `Price/RSI unavailable: ${err.message}`;
    }
  }

  // Subtitle names where prices and each EMA came from; the footnote says why Twelve Data wasn't used.
  function describeSources(d, tf, symbol) {
    const bySource = {};
    for (const p of EMA_PERIODS) (bySource[(d.ema_source || {})[p] || "unavailable"] ||= []).push(p);
    const groups = Object.entries(bySource);
    const emaText = groups.length === 1 ? groups[0][0] : groups.map(([src, ps]) => `${ps.join("/")} ${src}`).join(", ");
    if ($("rsiDesc")) $("rsiDesc").textContent =
      `${TF_LABELS[tf]} candles, EMAs and RSI (14) · ${symbol} · prices: ${d.source || "–"} · EMAs: ${emaText}`;
    const notes = [];
    if (bySource.calculated) notes.push(`${bySource.calculated.join("/")} EMA calculated from Yahoo closes`);
    if (bySource.unavailable) notes.push(`${bySource.unavailable.join("/")} EMA unavailable`);
    if ($("rsiStatus")) $("rsiStatus").textContent =
      notes.length ? `${notes.join("; ")}${d.ema_note ? ` - Twelve Data: ${d.ema_note}` : ""}` : "";
  }

  function destroyPriceRSI() {
    if (priceChart) { priceChart.destroy(); priceChart = null; }
    if (rsiChart) { rsiChart.destroy(); rsiChart = null; }
    hoverIdx = null;
  }

  // Shares the hovered bar index between the two charts and draws a vertical line at it on both.
  // Positions come from the x scale, so the crosshair still works whichever layers are hidden.
  const crosshair = {
    id: "crosshair",
    afterEvent(chart, args) {
      const { type, x, y } = args.event;
      const prev = hoverIdx;
      if (type === "mouseout") hoverIdx = null;
      else if (type === "mousemove" || type === "touchmove" || type === "touchstart") {
        const a = chart.chartArea, n = chart.data.labels.length;
        const inside = x >= a.left && x <= a.right && y >= a.top && y <= a.bottom;
        hoverIdx = inside && n ? Math.min(n - 1, Math.max(0, Math.round(chart.scales.x.getValueForPixel(x)))) : null;
      }
      if (hoverIdx === prev) return;
      args.changed = true;
      for (const other of [priceChart, rsiChart]) if (other && other !== chart) other.draw();
    },
    afterDatasetsDraw(chart) {
      if (hoverIdx == null || hoverIdx >= chart.data.labels.length) return;
      const px = chart.scales.x.getPixelForValue(hoverIdx);
      const { ctx, chartArea: { top, bottom } } = chart;
      ctx.save();
      ctx.strokeStyle = cssVar("--ink-2");
      ctx.globalAlpha = 0.5;
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(px, top); ctx.lineTo(px, bottom); ctx.stroke();
      ctx.restore();
    },
  };

  function drawPriceRSI({ timestamp, rsi, open, high, low, close, ema, timezone }, tf) {
    const priceCanvas = $("priceChart"), rsiCanvas = $("rsiChart");
    if (!priceCanvas || !rsiCanvas) return;
    if (typeof Chart === "undefined") throw new Error("Chart.js didn't load (check your connection to cdn.jsdelivr.net).");
    if (!open || !high || !low || !close || close.length !== rsi.length || !ema || Array.isArray(ema))
      throw new Error("Price data is missing or outdated - restart the dashboard server.");

    // Label bars in the exchange's time zone (UTC for Finnhub) so dates and session times don't shift.
    const labelFmt = {
      "4h": { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" },
      M: { month: "short", year: "numeric" },
    }[tf] || { month: "short", day: "numeric", year: "2-digit" };
    const fmt = new Intl.DateTimeFormat(undefined, { ...labelFmt, timeZone: timezone || "UTC" });
    const labels = timestamp.map((t) => fmt.format(new Date(t * 1000)));
    const grid = cssVar("--grid"), tick = cssVar("--axis-label");
    const red = cssVar("--critical"), green = cssVar("--good");
    const candleColor = (i) => close[i] >= open[i] ? green : red;
    const fixWidth = (scale) => { scale.width = Y_AXIS_WIDTH; };
    const priceFmt = (v) => v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    // Both tooltips show the full bar (OHLC, visible EMAs, RSI) so either chart can be read on its own.
    const tooltip = {
      filter: (item, i) => i === 0,
      callbacks: {
        label: (ctx) => {
          const i = ctx.dataIndex;
          const emaLines = EMA_PERIODS.filter((p) => layers[`ema${p}`] && ema[p] && ema[p][i] != null)
            .map((p) => `${p} EMA: ${priceFmt(ema[p][i])}`);
          return [
            `O ${priceFmt(open[i])}  H ${priceFmt(high[i])}`,
            `L ${priceFmt(low[i])}  C ${priceFmt(close[i])}`,
            ...emaLines,
            `RSI: ${rsi[i].toFixed(2)}`,
          ];
        },
      },
    };
    const base = {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      plugins: { legend: { display: false }, tooltip },
    };
    // Both x axes use offset: true (bar-style half-slot padding) so candles and RSI points share x positions.
    const xAxis = { offset: true, grid: { display: false } };
    const xTicks = { maxTicksLimit: 8, maxRotation: 0, color: tick };
    const refLine = (label, value, color) => ({
      label, data: Array(labels.length).fill(value), borderColor: color, borderWidth: 1,
      borderDash: [6, 4], pointRadius: 0, pointHoverRadius: 0, fill: false,
    });
    // RSI extremes marked on the price chart: ▼ above the high when RSI ≥ 70, ▲ below the low when ≤ 30.
    const marker = (label, values, color, rotation) => ({
      type: "line", layer: "markers", label, data: values, showLine: false, order: 0,
      pointStyle: "triangle", rotation, pointRadius: 4, pointHoverRadius: 4,
      pointBackgroundColor: color, pointBorderWidth: 0,
    });
    const emaLine = (p) => ({
      type: "line", layer: `ema${p}`, label: `${p} EMA`, data: ema[p] || [], borderColor: cssVar(`--ema${p}`),
      borderWidth: p === 200 ? 1.75 : 1.25, pointRadius: 0, pointHoverRadius: 0, tension: 0, spanGaps: false, order: 1,
    });

    destroyPriceRSI();
    if ($("rsiWrap")) $("rsiWrap").style.display = layers.rsi ? "" : "none";
    const priceSets = [
      // Candle body: floating bar from open to close.
      { layer: "candles", label: "Body", data: open.map((o, i) => [Math.min(o, close[i]), Math.max(o, close[i])]),
        backgroundColor: (ctx) => candleColor(ctx.dataIndex), borderWidth: 0, borderSkipped: false,
        minBarLength: 1, barPercentage: 0.7, categoryPercentage: 1, grouped: false, order: 2 },
      // Wick: thin floating bar from low to high, drawn behind the body.
      { layer: "candles", label: "Wick", data: low.map((l, i) => [l, high[i]]),
        backgroundColor: (ctx) => candleColor(ctx.dataIndex), borderWidth: 0,
        barThickness: 1, grouped: false, order: 3 },
      ...EMA_PERIODS.map(emaLine),
      marker("RSI ≥ 70", high.map((h, i) => rsi[i] >= 70 ? h : null), red, 180),
      marker("RSI ≤ 30", low.map((l, i) => rsi[i] <= 30 ? l : null), green, 0),
    ];
    for (const ds of priceSets) ds.hidden = !layers[ds.layer];

    priceChart = new Chart(priceCanvas, {
      type: "bar",
      data: { labels, datasets: priceSets },
      options: {
        ...base,
        scales: {
          y: { beginAtZero: false, grace: "4%", afterFit: fixWidth,
            ticks: { color: tick, callback: (v) => v.toLocaleString(undefined, { maximumFractionDigits: v >= 100 ? 0 : 2 }) },
            grid: { color: grid } },
          x: { ...xAxis, ticks: { ...xTicks, display: !layers.rsi } },
        },
      },
      plugins: [crosshair],
    });

    rsiChart = new Chart(rsiCanvas, {
      type: "line",
      data: {
        labels,
        datasets: [
          { label: "RSI (14)", data: rsi, borderColor: cssVar("--rsi"), borderWidth: 2,
            pointRadius: 0, pointHoverRadius: 3, tension: 0.2 },
          refLine("Overbought (70)", 70, red),
          refLine("Oversold (30)", 30, green),
        ],
      },
      options: {
        ...base,
        scales: {
          y: { min: 0, max: 100, afterFit: fixWidth, grid: { color: grid },
            // Only the levels that matter; autoSkip off or a short chart drops 30/50/70.
            afterBuildTicks: (scale) => { scale.ticks = [0, 30, 50, 70, 100].map((value) => ({ value })); },
            ticks: { autoSkip: false, color: tick } },
          x: { ...xAxis, ticks: xTicks },
        },
      },
      plugins: [crosshair],
    });
  }

  let resizeTimer;
  window.addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(drawCharts, 120); });
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => lastReport && render(lastReport));

  // ---------- Tastytrade trading ----------
  const TRADE_TOKEN = document.querySelector('meta[name="trade-token"]').content;  // set by the server on each page load (base.html)
  const tradeCard = $("trade-card");
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const INDEX_ROOTS = new Set(["SPX", "SPXW", "NDX", "NDXP", "RUT", "RUTW", "XSP", "DJX", "VIX", "VIXW"]);
  const ticket = { legs: [], priceTouched: false, preview: null, previewKey: null, busy: false };
  let tasty = null;

  async function tastyApi(path, body) {
    const res = await fetch(path, {
      method: body ? "POST" : "GET",
      headers: { "X-Trade-Token": TRADE_TOKEN, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
    if (!res.ok) { const e = new Error(data.error || `HTTP ${res.status}`); e.data = data; throw e; }
    return data;
  }

  function parseOcc(sym) {
    const m = /^([A-Z]+)\s*(\d{2})(\d{2})(\d{2})([CP])(\d{8})$/.exec(sym || "");
    if (!m) return null;
    return { root: m[1], expiry: `${MONTHS[+m[3] - 1]} ${+m[4]} '${m[2]}`, cp: m[5] === "C" ? "Call" : "Put", strike: +m[6] / 1000 };
  }
  const legLabel = (sym) => {
    const o = parseOcc(sym);
    return o ? `${o.root} ${o.expiry} ${o.strike.toLocaleString(undefined, { maximumFractionDigits: 2 })} ${o.cp}` : sym;
  };
  const isBuy = (action) => action.startsWith("Buy");
  const legMid = (l) => (isNum(l.bid) && isNum(l.ask) && l.ask > 0 ? (l.bid + l.ask) / 2 : null);

  function tickSize(price) {
    const roots = ticket.legs.map((l) => parseOcc(l.symbol)?.root);
    if (roots.length && roots.every((r) => INDEX_ROOTS.has(r))) return ticket.legs.length === 1 && price >= 3 ? 0.10 : 0.05;
    return 0.01;
  }
  const roundTick = (price) => { const t = tickSize(price); return Math.round(Math.round(price / t) * t * 100) / 100; };

  function netMid() {  // positive = debit, negative = credit (per 1 unit of the order)
    let total = 0;
    for (const l of ticket.legs) { const m = legMid(l); if (m == null) return null; total += isBuy(l.action) ? m : -m; }
    return total;
  }

  function ticketPayload() {
    return {
      legs: ticket.legs.map((l) => ({ symbol: l.symbol, action: l.action })),
      quantity: parseInt($("t-qty").value, 10),
      price: parseFloat($("t-price").value),
      price_effect: $("t-effect").value,
      time_in_force: $("t-tif").value,
    };
  }
  const ticketKey = () => JSON.stringify(ticketPayload());

  function autoPrice() {
    const net = netMid();
    if (net == null) { $("t-mid-hint").textContent = ticket.legs.length ? "No CBOE quote for every leg - enter a limit price." : ""; return; }
    $("t-effect").value = net >= 0 ? "Debit" : "Credit";
    if (!ticket.priceTouched) $("t-price").value = roundTick(Math.abs(net)).toFixed(2);
    $("t-mid-hint").textContent = `CBOE delayed mid: ${Math.abs(net).toFixed(2)} ${net >= 0 ? "debit" : "credit"} per unit · tick ${tickSize(Math.abs(net)).toFixed(2)}`;
  }

  function addLeg(symbol, action, bid, ask) {
    const existing = ticket.legs.find((l) => l.symbol === symbol);
    if (existing) {
      if (existing.action === action) ticket.legs = ticket.legs.filter((l) => l !== existing);  // same click again = remove
      else existing.action = action;
    } else {
      if (ticket.legs.length >= 4) { showResult("bad", "An order can have at most 4 legs."); return; }
      ticket.legs.push({ symbol, action, bid, ask });
    }
    ticket.priceTouched = false;
    ticketChanged();
    autoPrice();
  }

  function renderLegs() {
    const box = $("ticket-legs");
    if (!ticket.legs.length) {
      box.innerHTML = '<div class="hint" style="margin:0">No legs yet. Click a Bid or Ask in the option chain above.</div>';
      return;
    }
    box.innerHTML = ticket.legs.map((l, i) => `
      <div class="leg">
        <select data-i="${i}" aria-label="Action for ${esc(legLabel(l.symbol))}">
          ${["Buy to Open", "Sell to Open", "Buy to Close", "Sell to Close"].map((a) => `<option${a === l.action ? " selected" : ""}>${a}</option>`).join("")}
        </select>
        <div class="sym">${esc(legLabel(l.symbol))}<small>${esc(l.symbol)}</small></div>
        <div class="q num">${isNum(l.bid) ? l.bid.toFixed(2) : "–"} × ${isNum(l.ask) ? l.ask.toFixed(2) : "–"}</div>
        <button type="button" class="x" data-i="${i}" title="Remove leg" aria-label="Remove leg">✕</button>
      </div>`).join("");
    box.querySelectorAll("select").forEach((sel) => sel.addEventListener("change", () => {
      ticket.legs[+sel.dataset.i].action = sel.value; ticket.priceTouched = false; ticketChanged(); autoPrice();
    }));
    box.querySelectorAll("button.x").forEach((b) => b.addEventListener("click", () => {
      ticket.legs.splice(+b.dataset.i, 1); ticket.priceTouched = false; ticketChanged(); autoPrice();
    }));
  }

  function markTicketCells() {
    document.querySelectorAll("button.px").forEach((b) => {
      b.classList.toggle("in-ticket", ticket.legs.some((l) => l.symbol === b.dataset.sym && l.action === b.dataset.action));
    });
  }

  function updateGate() {
    const valid = ticket.preview && ticket.preview.ok && ticket.previewKey === ticketKey();
    const ready = tasty && tasty.configured && !tasty.error;
    $("t-preview").disabled = ticket.busy || !ready || !ticket.legs.length;
    $("t-place").disabled = ticket.busy || !ready || !valid;
    $("t-place").textContent = tasty && !tasty.dry_run ? "Place LIVE order…" : "Place order (dry run)…";
    $("t-gate").textContent = !ready ? "Trading unavailable - see the status above."
      : !ticket.legs.length ? "Add at least one leg to build an order."
      : valid ? "Validated by Tastytrade. Review and place." : "Preview the order first - Place unlocks once Tastytrade validates this exact ticket.";
  }

  function ticketChanged() {
    if (ticket.previewKey && ticket.previewKey !== ticketKey()) ticket.preview = null;
    renderLegs(); markTicketCells(); updateGate();
  }

  function showResult(kind, html) {
    $("t-result").innerHTML = html ? `<div class="result ${kind}">${html}</div>` : "";
  }
  const money2 = (v) => isNum(v) ? (v < 0 ? "-$" : "$") + Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "–";
  const listOf = (items, cls) => items && items.length ? `<ul>${items.map((m) => `<li class="${cls}">${esc(m)}</li>`).join("")}</ul>` : "";

  function effectSummary(r) {
    return `<dl class="kv num" style="margin-top:6px">
      <dt>Buying-power change</dt><dd>${money2(r.buying_power_change)}</dd>
      <dt>Buying power after</dt><dd>${money2(r.new_buying_power)}</dd>
      ${isNum(r.margin_requirement) ? `<dt>Margin requirement</dt><dd>${money2(r.margin_requirement)}</dd>` : ""}
      <dt>Fees</dt><dd>${money2(r.fees)}</dd></dl>`;
  }

  async function doPreview() {
    if (!ticket.legs.length) return;
    const key = ticketKey();
    ticket.busy = true; updateGate();
    showResult("", "Asking Tastytrade to validate the order…");
    try {
      const r = await tastyApi("/api/tasty/preview", ticketPayload());
      ticket.preview = r; ticket.previewKey = key;
      const mid = isNum(r.tasty_mid)
        ? `<div style="margin-top:6px">Tastytrade live mid: <b class="num">${Math.abs(r.tasty_mid).toFixed(2)} ${r.tasty_mid >= 0 ? "debit" : "credit"}</b>
           <button type="button" class="btn small" id="use-mid">Use this price</button></div>` : "";
      const quotes = r.quotes ? `<div class="hint">${Object.entries(r.quotes).map(([s, q]) =>
          `${esc(legLabel(s))}: ${isNum(q.bid) ? q.bid.toFixed(2) : "–"} × ${isNum(q.ask) ? q.ask.toFixed(2) : "–"}`).join(" · ")}</div>` : "";
      showResult(r.ok ? "good" : "bad",
        `<b>${r.ok ? "✓ Tastytrade accepted this order in a dry run." : "✕ Tastytrade would reject this order."}</b>
         ${listOf(r.errors, "err")}${listOf(r.warnings, "warn")}${r.ok ? effectSummary(r) : ""}${mid}${quotes}`);
      $("use-mid")?.addEventListener("click", () => {
        $("t-price").value = roundTick(Math.abs(r.tasty_mid)).toFixed(2);
        $("t-effect").value = r.tasty_mid >= 0 ? "Debit" : "Credit";
        ticket.priceTouched = true; ticketChanged();
      });
    } catch (err) {
      ticket.preview = null;
      showResult("bad", `<b>✕ Preview failed.</b> ${esc(err.message)}${listOf(err.data?.errors?.length > 1 ? err.data.errors : null, "err")}`);
    } finally {
      ticket.busy = false; updateGate();
    }
  }

  function openConfirm() {
    const p = ticketPayload(), live = !tasty.dry_run;
    const legsHtml = p.legs.map((l) => `<li><b>${esc(l.action)}</b> ${p.quantity} × ${esc(legLabel(l.symbol))}</li>`).join("");
    $("confirm-body").innerHTML = `
      <h3>${live ? "Send a LIVE order?" : "Send a dry-run order?"}</h3>
      <div class="badges" style="margin:6px 0 10px">
        <span class="badge ${live ? "live" : "dry"}"><span class="dot"></span>${live ? "LIVE ORDERS" : "DRY RUN"}</span>
        <span class="badge"><span class="dot"></span>${esc(tasty.env === "live" ? "Production" : "Sandbox (cert)")}</span>
        <span class="badge"><span class="dot"></span>Account ${esc(tasty.account || "")}</span></div>
      <ul style="margin:0 0 8px;padding-left:18px">${legsHtml}</ul>
      <dl class="kv num">
        <dt>Limit price</dt><dd>${p.price.toFixed(2)} ${esc(p.price_effect.toLowerCase())}</dd>
        <dt>Total (× 100 × qty)</dt><dd>${money2(p.price * 100 * p.quantity)}</dd>
        <dt>Time in force</dt><dd>${esc(p.time_in_force)}</dd>
        <dt>Buying-power change</dt><dd>${money2(ticket.preview?.buying_power_change)}</dd></dl>
      ${live ? '<div class="live-warn">This sends a real order to your Tastytrade account.</div>'
             : '<div class="hint">DRY_RUN is on: Tastytrade validates the order but does not place it.</div>'}`;
    $("confirm-send").textContent = live ? "Send live order" : "Send dry run";
    $("confirm").returnValue = "";
    $("confirm").showModal();
  }

  async function doPlace() {
    const key = ticketKey();
    if (!(ticket.preview && ticket.preview.ok && ticket.previewKey === key)) { updateGate(); return; }
    ticket.busy = true; updateGate();
    showResult("", "Sending order…");
    try {
      const r = await tastyApi("/api/tasty/place", { ...ticketPayload(), confirm: true });
      if (r.dry_run) {
        showResult("good", `<b>✓ Dry run accepted - no order was sent</b> (DRY_RUN is on).${listOf(r.warnings, "warn")}${effectSummary(r)}`);
      } else {
        showResult("good", `<b>✓ Order ${esc(r.order.id)} sent.</b> Status: <b id="order-status">${esc(r.order.status)}</b>${listOf(r.warnings, "warn")}`);
        ticket.preview = null;  // a new order needs a fresh preview
        pollOrder(r.order.id);
      }
    } catch (err) {
      showResult("bad", `<b>✕ Order failed.</b> ${esc(err.message)}`);
    } finally {
      ticket.busy = false; updateGate(); loadOrders();
    }
  }

  async function pollOrder(id) {
    const done = new Set(["Filled", "Rejected", "Cancelled", "Expired"]);
    for (let i = 0; i < 15; i++) {
      await new Promise((r) => setTimeout(r, 2000));
      try {
        const o = await tastyApi(`/api/tasty/order/${encodeURIComponent(id)}`);
        const el = $("order-status");
        if (el) el.textContent = o.status + (o.reject_reason ? ` - ${o.reject_reason}` : "");
        if (done.has(o.status)) break;
      } catch { /* keep polling */ }
    }
    loadOrders();
  }

  async function loadOrders() {
    const box = $("orders");
    if (!tasty || !tasty.configured || tasty.error) { box.innerHTML = '<div class="hint">Not connected.</div>'; return; }
    try {
      const { orders } = await tastyApi("/api/tasty/orders");
      if (!orders.length) { box.innerHTML = '<div class="hint" style="margin:0">No working orders.</div>'; return; }
      box.innerHTML = `<table class="orders num"><thead><tr><th>Order</th><th>Legs</th><th class="r">Price</th><th>Status</th><th></th></tr></thead><tbody>
        ${orders.map((o) => `<tr><td>${esc(o.id)}<div class="hint" style="margin:0">${esc(o.time_in_force || "")}</div></td>
          <td>${o.legs.map((l) => `${esc(l.action)} ${l.quantity ?? ""} ${esc(legLabel(l.symbol))}`).join("<br>")}</td>
          <td class="r">${isNum(o.price) ? o.price.toFixed(2) : "–"} ${esc((o.price_effect || "").toLowerCase())}</td>
          <td>${esc(o.status)}</td>
          <td class="r">${o.cancellable ? `<button type="button" class="btn small" data-cancel="${esc(o.id)}">Cancel</button>` : ""}</td></tr>`).join("")}
        </tbody></table>`;
      box.querySelectorAll("[data-cancel]").forEach((b) => b.addEventListener("click", async () => {
        if (!confirm(`Cancel order ${b.dataset.cancel}?`)) return;
        b.disabled = true;
        try { await tastyApi("/api/tasty/cancel", { id: b.dataset.cancel }); }
        catch (err) { alert("Cancel failed: " + err.message); }
        loadOrders();
      }));
    } catch (err) {
      box.innerHTML = `<div class="hint" style="color:var(--critical)">Couldn't load orders: ${esc(err.message)}</div>`;
    }
  }

  async function loadTastyStatus() {
    try { tasty = await tastyApi("/api/tasty/status"); }
    catch (err) { tasty = { configured: false, error: err.message }; }
    const b = [];
    if (tasty.configured && !tasty.error) {
      b.push('<span class="badge ok"><span class="dot"></span>Connected</span>');
      b.push(tasty.dry_run ? '<span class="badge dry"><span class="dot"></span>DRY RUN</span>'
                           : '<span class="badge live"><span class="dot"></span>LIVE ORDERS</span>');
      b.push(`<span class="badge"><span class="dot"></span>${tasty.env === "live" ? "Production" : "Sandbox (cert)"}</span>`);
      $("trade-acct").innerHTML = `<span>Account <b>${esc(tasty.account)}</b></span>
        <span>Net liq <b>${money2(tasty.net_liq)}</b></span>
        <span>Option buying power <b>${money2(tasty.buying_power)}</b></span>
        <span>Max quantity <b>${tasty.max_contracts}</b></span>`;
      $("t-qty").max = tasty.max_contracts;
    } else {
      b.push('<span class="badge live"><span class="dot"></span>Not connected</span>');
      $("trade-acct").innerHTML = `<span style="color:var(--critical)">${esc(tasty.error || "Not configured")}</span>`;
    }
    $("trade-badges").innerHTML = b.join("");
    updateGate();
    loadOrders();
  }

  // Bid/Ask clicks anywhere in the report (the chain table is re-rendered on every fetch).
  $("content").addEventListener("click", (e) => {
    const b = e.target.closest("button.px");
    if (!b) return;
    addLeg(b.dataset.sym, b.dataset.action, parseFloat(b.dataset.bid), parseFloat(b.dataset.ask));
  });
  for (const id of ["t-qty", "t-price", "t-effect", "t-tif"]) {
    $(id).addEventListener("input", () => { if (id === "t-price") ticket.priceTouched = true; ticketChanged(); });
  }
  $("t-preview").addEventListener("click", doPreview);
  $("t-place").addEventListener("click", () => { if (!$("t-place").disabled) openConfirm(); });
  $("confirm").addEventListener("close", () => { if ($("confirm").returnValue === "send") doPlace(); });
  $("t-clear").addEventListener("click", () => { ticket.legs = []; ticket.preview = null; ticket.priceTouched = false; $("t-price").value = ""; showResult(); ticketChanged(); autoPrice(); });
  $("orders-refresh").addEventListener("click", loadOrders);
  renderLegs();
  updateGate();
  loadTastyStatus();

  // ---------- presets / form ----------
  const form = $("controls");
  let presets = null;

  fetch("/api/presets").then((r) => r.json()).then((p) => {
    presets = p;
    const sel = $("vol");
    p.vol_indices.forEach((v) => { const o = document.createElement("option"); o.value = v; o.textContent = v; sel.appendChild(o); });
    applySaved();
    updatePlaceholders();
  }).catch(() => { /* presets are optional */ });

  function updatePlaceholders() {
    if (!presets) return;
    const s = $("symbol").value.trim().toUpperCase();
    const idx = presets.indices[s];
    const vol = idx ? idx.vol_index : presets.vol_index_for[s];
    $("vol").options[0].textContent = vol ? `Auto (${vol})` : "Auto (none)";
    $("dark").placeholder = idx ? `Auto (${idx.dark})` : `Auto (${s || "symbol"})`;
  }
  $("symbol").addEventListener("input", updatePlaceholders);

  function readForm() {
    return {
      symbol: $("symbol").value.trim().toUpperCase() || "SPX",
      dte: $("dte").value || "30",
      strikes: $("strikes").value || "8",
      vol: $("vol").value,
      dark: $("dark").value.trim().toUpperCase(),
      auto: $("auto").value,
    };
  }
  function applySaved() {
    const url = new URLSearchParams(location.search);
    const saved = store.get("od.config") || {};
    for (const k of ["symbol", "dte", "strikes", "vol", "dark", "auto"]) {
      const v = url.get(k) ?? saved[k];
      if (v != null && $(k)) $(k).value = v;
    }
    if ($("vol").value || $("dark").value) $("adv").open = true;
  }
  applySaved();

  let inflight = null, autoTimer = null;

  async function run() {
    if (inflight) return;
    const cfg = readForm();
    store.set("od.config", cfg);
    const qs = new URLSearchParams({ symbol: cfg.symbol, dte: cfg.dte, strikes: cfg.strikes, vol: cfg.vol, dark: cfg.dark });
    history.replaceState(null, "", "?" + new URLSearchParams({ symbol: cfg.symbol, dte: cfg.dte }).toString());

    const btn = $("run");
    btn.disabled = true; btn.classList.add("loading"); $("run-label").textContent = "Fetching…";
    $("content").classList.add("loading-veil");
    inflight = new AbortController();
    try {
      const res = await fetch("/api/report?" + qs, { signal: inflight.signal });
      const body = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
      if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
      render(body);
    } catch (err) {
      $("banners").innerHTML = `<div class="banner err" role="alert"><span class="ico">✕</span><div><b>Run failed.</b> ${esc(err.message)}${
        err instanceof TypeError ? " - is <code>python options_dashboard.py</code> still running?" : ""}</div></div>`;
    } finally {
      inflight = null;
      btn.disabled = false; btn.classList.remove("loading"); $("run-label").textContent = "Fetch data";
      $("content").classList.remove("loading-veil");
    }
  }

  function scheduleAuto() {
    clearInterval(autoTimer);
    const mins = +$("auto").value;
    if (mins > 0) autoTimer = setInterval(run, mins * 60000);
  }

  form.addEventListener("submit", (e) => { e.preventDefault(); run(); });
  $("auto").addEventListener("change", () => { store.set("od.config", readForm()); scheduleAuto(); });
  scheduleAuto();
  run();
})();
