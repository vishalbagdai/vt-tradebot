"""Backtest and optimization reports: CSV, Excel (.xlsx, openpyxl) and a self-contained HTML page.

    write_reports(result, "reports/ema_pullback_short_20261117_1030")  -> {"csv": [...], "xlsx": path, "html": path}

CSV: metrics.csv, trades.csv (trade-by-trade log), equity.csv, daily.csv (+ ranking.csv for optimizations).
"""

from __future__ import annotations

import csv
import html
import json
from pathlib import Path

METRIC_LABELS = [
    ("net_profit", "Net profit", "$"), ("return_pct", "Return", "%"), ("profit_factor", "Profit factor", ""),
    ("sharpe", "Sharpe ratio", ""), ("sortino", "Sortino ratio", ""), ("calmar", "Calmar ratio", ""),
    ("win_rate", "Win rate", "%"), ("trades", "Trades", ""), ("avg_trade", "Average trade", "$"),
    ("largest_win", "Largest win", "$"), ("largest_loss", "Largest loss", "$"), ("expectancy", "Expectancy", "$"),
    ("expectancy_r", "Expectancy (R)", "R"), ("max_drawdown", "Max drawdown", "$"),
    ("max_drawdown_pct", "Max drawdown", "%"), ("current_drawdown", "Current drawdown", "$"),
    ("recovery_factor", "Recovery factor", ""), ("cagr_pct", "CAGR", "%"), ("commissions", "Commissions", "$"),
    ("avg_bars_held", "Avg bars held", ""), ("max_consecutive_losses", "Max consecutive losses", ""),
]
TRADE_COLUMNS = ["strategy", "symbol", "side", "qty", "entry_time", "entry_price", "exit_time", "exit_price", "pnl",
                 "r_multiple", "commission", "bars_held", "mae", "mfe", "entry_reason", "exit_reason"]


def _fmt(value, unit: str) -> str:
    if value is None:
        return "—"
    if unit == "$":
        return f"${value:,.2f}"
    if unit == "%":
        return f"{value:,.2f}%"
    if unit == "R":
        return f"{value:+.3f}R"
    return f"{value:,}" if isinstance(value, int) else f"{value:,.3f}"


def _write_csv(path: Path, rows: list[dict], columns: list[str] | None = None) -> Path:
    columns = columns or (list(rows[0]) if rows else [])
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


def write_csv(result: dict, out: Path) -> list[Path]:
    paths = [_write_csv(out / "metrics.csv", [{"metric": k, "value": v} for k, v in result["metrics"].items()])]
    paths.append(_write_csv(out / "trades.csv", result["trades"], TRADE_COLUMNS))
    paths.append(_write_csv(out / "equity.csv", result["equity"], ["time", "equity"]))
    paths.append(_write_csv(out / "daily.csv", result["daily"], ["day", "pnl", "equity"]))
    if result.get("ranking"):
        paths.append(_write_csv(out / "ranking.csv", result["ranking"]))
    return paths


def write_excel(result: dict, path: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws.append(["Metric", "Value"])
    for key, label, unit in METRIC_LABELS:
        ws.append([f"{label}{' (' + unit + ')' if unit in ('$', '%') else ''}", result["metrics"].get(key)])
    for name, m in (result.get("by_strategy") or {}).items():
        ws.append([])
        ws.append([f"Strategy: {name}"])
        for key, label, _ in METRIC_LABELS:
            ws.append([label, m.get(key)])
    sheets = [("Trades", result["trades"], TRADE_COLUMNS), ("Equity", result["equity"], ["time", "equity"]),
              ("Daily", result["daily"], ["day", "pnl", "equity"])]
    if result.get("ranking"):
        sheets.append(("Ranking", result["ranking"], list(result["ranking"][0])))
    if result.get("walk_forward"):
        sheets.append(("Walk forward", result["walk_forward"]["windows"],
                       list(result["walk_forward"]["windows"][0]) if result["walk_forward"]["windows"] else []))
    for title, rows, cols in sheets:
        sh = wb.create_sheet(title)
        sh.append(cols)
        for r in rows:
            sh.append([json.dumps(r.get(c)) if isinstance(r.get(c), (dict, list)) else r.get(c) for c in cols])
    for sh in wb.worksheets:
        for cell in sh[1]:
            cell.font = Font(bold=True)
        sh.freeze_panes = "A2"
    wb.save(path)
    return path


def _svg_curve(points: list[float], width=900, height=220) -> str:
    if len(points) < 2:
        return "<p class='muted'>Not enough data for a chart.</p>"
    lo, hi = min(points), max(points)
    span = (hi - lo) or 1.0
    step = width / (len(points) - 1)
    path = " ".join(f"{'M' if i == 0 else 'L'}{i * step:.1f},{height - (p - lo) / span * (height - 20) - 10:.1f}"
                    for i, p in enumerate(points))
    return (f"<svg viewBox='0 0 {width} {height}' role='img' aria-label='Equity curve' preserveAspectRatio='none'>"
            f"<path d='{path}' fill='none' stroke='var(--accent)' stroke-width='2'/>"
            f"<text x='4' y='14' class='axis'>${hi:,.0f}</text><text x='4' y='{height - 4}' class='axis'>${lo:,.0f}"
            f"</text></svg>")


def write_html(result: dict, path: Path, title: str = "Backtest report") -> Path:
    m = result["metrics"]
    tiles = "".join(f"<div class='tile'><div class='k'>{html.escape(label)}</div>"
                    f"<div class='v'>{html.escape(_fmt(m.get(key), unit))}</div></div>"
                    for key, label, unit in METRIC_LABELS)
    strategies = ", ".join(f"{s['name']} ({s['class']}, {s['timeframe']}, {'/'.join(s['symbols'])})"
                           for s in result.get("strategies", []))

    def table(rows, cols):
        head = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
        body = "".join("<tr>" + "".join(f"<td>{html.escape('' if r.get(c) is None else str(r.get(c)))}</td>"
                                        for c in cols) + "</tr>" for r in rows)
        return f"<div class='scroll'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"

    extra = ""
    if result.get("ranking"):
        cols = list(result["ranking"][0])
        extra += f"<h2>Optimization ranking</h2>{table(result['ranking'][:100], cols)}"
    if result.get("walk_forward"):
        wf = result["walk_forward"]
        cols = list(wf["windows"][0]) if wf["windows"] else []
        extra += (f"<h2>Walk-forward analysis</h2><p>Out-of-sample net profit ${wf['oos_metrics'].get('net_profit') or 0:,.2f}, "
                  f"efficiency {wf.get('efficiency')}</p>{table(wf['windows'], cols)}")
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{html.escape(title)}</title>
<style>
:root{{--page:#f9f9f7;--surface:#fff;--ink:#0b0b0b;--muted:#6f6d68;--border:rgba(11,11,11,.1);--accent:#2a78d6}}
@media (prefers-color-scheme:dark){{:root{{--page:#0d0d0d;--surface:#1a1a19;--ink:#fff;--muted:#a09e97;
--border:rgba(255,255,255,.1);--accent:#3987e5}}}}
body{{background:var(--page);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;margin:0}}
.wrap{{max-width:1180px;margin:0 auto;padding:24px 16px 48px}} h1{{font-size:22px;margin:0 0 4px}}
h2{{font-size:16px;margin:28px 0 10px}} .muted{{color:var(--muted)}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:8px}}
.tile{{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:10px 12px}}
.k{{color:var(--muted);font-size:12px}} .v{{font-size:17px;font-weight:600;font-variant-numeric:tabular-nums}}
.chart{{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:8px}}
svg{{width:100%;height:220px}} .axis{{fill:var(--muted);font-size:11px}}
.scroll{{overflow-x:auto;border:1px solid var(--border);border-radius:8px;background:var(--surface)}}
table{{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums;font-size:12.5px}}
th,td{{padding:6px 8px;border-bottom:1px solid var(--border);text-align:left;white-space:nowrap}}
th{{position:sticky;top:0;background:var(--surface)}}
</style></head><body><main class="wrap">
<h1>{html.escape(title)}</h1>
<p class="muted">{html.escape(strategies)} · {html.escape(str(result.get('start')))} → {html.escape(str(result.get('end')))}</p>
<h2>Summary</h2><div class="tiles">{tiles}</div>
<h2>Equity curve</h2><div class="chart">{_svg_curve([e['equity'] for e in result['equity']])}</div>
{extra}
<h2>Trades ({len(result['trades'])})</h2>{table(result['trades'], TRADE_COLUMNS)}
<h2>Daily P&amp;L</h2>{table(result['daily'], ['day', 'pnl', 'equity'])}
</main></body></html>"""
    path.write_text(doc, encoding="utf-8")
    return path


def write_reports(result: dict, out_dir, formats=("csv", "xlsx", "html"), title: str = "Backtest report") -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written = {}
    if "csv" in formats:
        written["csv"] = [str(p) for p in write_csv(result, out)]
    if "xlsx" in formats:
        written["xlsx"] = str(write_excel(result, out / "report.xlsx"))
    if "html" in formats:
        written["html"] = str(write_html(result, out / "report.html", title))
    (out / "result.json").write_text(json.dumps(result, default=str, indent=1), encoding="utf-8")
    written["json"] = str(out / "result.json")
    return written
