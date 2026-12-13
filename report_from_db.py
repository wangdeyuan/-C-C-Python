#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 MySQL 拉一次实跑记录，渲染成一份自包含的 HTML 报告。

为什么要有这个脚本：
    跑完模拟盘之后，成交和净值都在库里，但 mysql 命令行一次只能滚屏看一屏，
    截出来的图过两天就找不到对应关系了。这个脚本把「对账 + 汇总 + 曲线 + 明细」
    一次性固化成一个文件，谁拿到都能直接打开看，不依赖数据库在线。

用法：
    python report_from_db.py                       # DSN 读环境变量
    python report_from_db.py --out docs/r.html --dsn mysql://...

刻意零依赖：只用标准库 + pymysql（项目本来就有），图表是手写 SVG，
不引 CDN，断网/内网也能正常打开。
"""

import argparse
import datetime as dt
import html
import json
import math
import os
import sys
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import pymysql
    from pymysql.cursors import DictCursor
except ImportError:  # pragma: no cover
    pymysql = None

from storage import parse_dsn

# 与控制台一致的配色：盈利红、亏损绿（国内习惯）
PALETTE = [
    "#f2545b", "#ff9f43", "#f0b429", "#7ff0bd", "#2ecc8f",
    "#4c8dff", "#9b7bff", "#ff7ac6", "#59c2ff", "#c3cad4",
]


# ---------------------------------------------------------------- 取数

def connect(dsn: str):
    if pymysql is None:
        raise SystemExit("缺少 pymysql：pip install pymysql")
    cfg = parse_dsn(dsn)
    return pymysql.connect(**cfg, charset="utf8mb4", autocommit=True,
                           connect_timeout=8, read_timeout=30,
                           cursorclass=DictCursor)


def query(conn, sql: str, params: Sequence = ()) -> List[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(sql, tuple(params))
        return list(cur.fetchall() or [])


def load_all(dsn: str) -> Dict[str, Any]:
    conn = connect(dsn)
    try:
        instances = query(conn, """
            SELECT i.*, s.price AS cur_price, s.open_levels, s.open_count,
                   s.close_count, s.realized_pnl, s.unrealized_pnl, s.net_pnl,
                   s.fees, s.position_cost, s.tp_closes, s.drawdown_pct, s.tick
            FROM sg_instance i LEFT JOIN sg_state s ON s.instance_id = i.id
            ORDER BY i.base_asset, i.market, i.id
        """)
        trades = query(conn, """
            SELECT t.*, i.base_asset, i.market
            FROM sg_trade t JOIN sg_instance i ON i.id = t.instance_id
            ORDER BY t.id
        """)
        equity = query(conn, """
            SELECT e.*, i.base_asset, i.market
            FROM sg_equity e JOIN sg_instance i ON i.id = e.instance_id
            ORDER BY e.snap_ts, e.instance_id
        """)
        events = query(conn, "SELECT * FROM sg_event ORDER BY id")
    finally:
        conn.close()
    return {"instances": instances, "trades": trades,
            "equity": equity, "events": events}


def book_rows(state_dir: str) -> int:
    """数一遍本地 JSONL 账本的行数，用来和数据库对账。

    口径：数据库是「方便查询的副本」，本地账本是权威记录。
    两者不一致就说明落库丢过数据，这个必须一眼看见。
    """
    total = 0
    if not os.path.isdir(state_dir):
        return 0
    for name in os.listdir(state_dir):
        if not name.endswith(".trades.jsonl"):
            continue
        path = os.path.join(state_dir, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                total += sum(1 for line in fh if line.strip())
        except OSError:
            pass
    return total


# -------------------------------------------------------- 轮次与曲线数据

def split_rounds(equity: List[Dict[str, Any]], gap_seconds: float = 25.0):
    """把快照按时间间隙切成「轮次」。

    阈值取 25 秒，是从这批数据的实际分布反推的，不是随便定的：
        轮内最大跨度 18 秒（03:00:11 → 03:00:29，错峰启动导致）
        轮间最小间隔 35 秒（03:02:38 → 03:03:13，最后一轮收尾快照）
    夹在中间才能既不打散一轮，也不把相邻两轮粘成一轮。
    最初用 60 秒就吃了个亏：最后两批被合并成「20 个快照 / 10 实例」，
    曲线少一个拐点，看着像中途数据丢了。
    """
    if not equity:
        return []
    rounds: List[List[Dict[str, Any]]] = []
    cur = [equity[0]]
    for row in equity[1:]:
        prev = cur[-1]["snap_ts"]
        if (row["snap_ts"] - prev).total_seconds() > gap_seconds:
            rounds.append(cur)
            cur = [row]
        else:
            cur.append(row)
    rounds.append(cur)
    return rounds


def build_series(equity: List[Dict[str, Any]], instances: List[Dict[str, Any]]):
    """返回 (轮次列表, 合计序列, 每实例序列)。

    某路在某一轮没有快照时沿用上一轮的值，避免曲线断点被误读成「归零」。
    """
    rounds = split_rounds(equity)
    if not rounds:
        return [], [], []

    labels = [r[len(r) // 2]["snap_ts"] for r in rounds]

    # 实例 -> 轮次 -> net_pnl
    per: Dict[int, Dict[int, float]] = {}
    totals: List[float] = []
    for idx, rnd in enumerate(rounds):
        bucket: Dict[int, float] = {}
        for row in rnd:
            bucket[row["instance_id"]] = float(row["net_pnl"] or 0)
            per.setdefault(row["instance_id"], {})[idx] = float(row["net_pnl"] or 0)
        totals.append(round(sum(bucket.values()), 6))

    series = []
    for i in instances:
        vals = per.get(i["id"])
        if not vals:
            continue
        carried: List[Optional[float]] = []
        last = None
        for idx in range(len(rounds)):
            if idx in vals:
                last = vals[idx]
            carried.append(last)
        series.append({
            "name": f"{i['base_asset']}/{'合约' if i['market'] == 'swap' else '现货'}",
            "values": carried,
        })
    return labels, totals, series


# ---------------------------------------------------------------- SVG

def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def nice_step(span: float, ticks: int = 5) -> float:
    """把「跨度 / 刻度数」抬到 1、2、2.5、5、10 × 10^n 上。

    这样刻度落在整值（0.05 / 0.1 / 0.2），而不是 0.1428 这种。
    """
    if span <= 0:
        return 1.0
    raw = span / max(ticks, 1)
    mag = 10 ** math.floor(math.log10(raw))
    for mult in (1, 2, 2.5, 5, 10):
        if raw <= mult * mag:
            return mult * mag
    return 10 * mag


def svg_chart(series: List[Dict[str, Any]], *, width: int = 920,
              height: int = 300, x_labels: Sequence[str] = (),
              y_min: Optional[float] = None, y_max: Optional[float] = None,
              legend: bool = True) -> str:
    """手写折线图。series 每项：{name, values:[float|None], color?}"""
    pad_l, pad_r, pad_t, pad_b = 68, 18, 18, 40
    if legend:
        pad_t = 46
    w = width - pad_l - pad_r
    h = height - pad_t - pad_b

    values = [v for s in series for v in s["values"] if v is not None]
    if not values:
        return "<p class='muted'>没有可用数据</p>"

    lo = min(values + [0.0]) if y_min is None else y_min
    hi = max(values + [0.0]) if y_max is None else y_max
    if hi - lo < 1e-9:
        hi = lo + 1.0
    span = hi - lo
    # 先留 6% 余量，再把上下界扩到「整数刻度」上。
    # 不取整的话刻度会变成 +0.353 / +0.171 / -0.010 这种，读起来费劲。
    lo -= span * 0.06
    hi += span * 0.06
    step = nice_step(hi - lo, 5)
    lo = math.floor(lo / step) * step
    hi = math.ceil(hi / step) * step
    span = hi - lo
    ticks = max(1, int(round(span / step)))
    digits = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    tick_fmt = "{:+.%df}" % digits

    n = max(len(s["values"]) for s in series)
    step_x = w / max(n - 1, 1)

    def px(i: int) -> float:
        return pad_l + i * step_x

    def py(v: float) -> float:
        return pad_t + (hi - v) / span * h

    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" class="chart">']

    # y 网格 + 刻度
    for k in range(ticks + 1):
        v = hi - span * k / ticks
        y = py(v)
        cls = "grid zero" if abs(v) < step * 0.001 else "grid"
        parts.append(f'<line class="{cls}" x1="{pad_l:.1f}" y1="{y:.1f}" '
                     f'x2="{width - pad_r:.1f}" y2="{y:.1f}"/>')
        parts.append(f'<text class="tick" x="{pad_l - 10:.1f}" y="{y + 4:.1f}" '
                     f'text-anchor="end">{tick_fmt.format(v)}</text>')

    # x 标签（点多时只标首尾和中间）
    if x_labels:
        idxs = list(range(len(x_labels)))
        if len(idxs) > 9:
            keep = {0, len(idxs) - 1}
            keep.update(round(len(idxs) * k / 5) for k in range(1, 5))
            idxs = sorted(keep)
        for i in idxs:
            # 首尾改用 start/end 对齐：middle 会让「03:03:13」越过右边界被裁掉
            if i == 0 and len(x_labels) > 1:
                anchor, dx = "start", -4
            elif i == len(x_labels) - 1 and len(x_labels) > 1:
                anchor, dx = "end", 4
            else:
                anchor, dx = "middle", 0
            parts.append(f'<text class="tick" x="{px(i) + dx:.1f}" '
                         f'y="{height - pad_b + 18:.1f}" text-anchor="{anchor}">'
                         f'{esc(x_labels[i])}</text>')

    # 折线
    for si, s in enumerate(series):
        color = s.get("color") or PALETTE[si % len(PALETTE)]
        pts = [(px(i), py(v)) for i, v in enumerate(s["values"]) if v is not None]
        if not pts:
            continue
        d = "M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in pts)
        dash = ' stroke-dasharray="6 4"' if s.get("dashed") else ""
        parts.append(f'<path d="{d}" fill="none" stroke="{color}" '
                     f'stroke-width="{2.4 if s.get("emphasis") else 1.7}"'
                     f'{dash} stroke-linejoin="round" stroke-linecap="round"/>')
        for i, v in enumerate(s["values"]):
            if v is None:
                continue
            parts.append(f'<circle cx="{px(i):.1f}" cy="{py(v):.1f}" r="2.6" '
                         f'fill="{color}"><title>{esc(s["name"])} '
                         f'{v:+.4f}U @ {esc(x_labels[i]) if i < len(x_labels) else "-"}'
                         f'</title></circle>')

    # 图例
    if legend:
        x = pad_l
        for si, s in enumerate(series):
            color = s.get("color") or PALETTE[si % len(PALETTE)]
            label = s["name"]
            parts.append(f'<rect x="{x}" y="14" width="14" height="3" rx="1.5" '
                         f'fill="{color}"/>')
            parts.append(f'<text class="legend" x="{x + 20}" y="19">{esc(label)}</text>')
            x += 26 + len(label) * 7.4
            if x > width - pad_r - 90:
                break

    parts.append("</svg>")
    return "".join(parts)


def svg_bars(rows: List[Dict[str, Any]], *, width: int = 920) -> str:
    """每实例「已实现 / 浮动」双色横向对比条。"""
    if not rows:
        return "<p class='muted'>没有数据</p>"
    bar_h, gap, left = 22, 12, 118
    height = len(rows) * (bar_h + gap) + 24
    vals = [float(r["realized_pnl"] or 0) for r in rows] + \
           [float(r["unrealized_pnl"] or 0) for r in rows]
    lo = min(vals + [0.0])
    hi = max(vals + [0.0])
    if hi - lo < 1e-9:
        hi = lo + 0.1
    span = hi - lo
    plot_w = width - left - 60
    zero_x = left + (0 - lo) / span * plot_w

    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" class="chart">']
    parts.append(f'<line class="grid zero" x1="{zero_x:.1f}" y1="6" '
                 f'x2="{zero_x:.1f}" y2="{height - 18}"/>')
    for ri, r in enumerate(rows):
        y = 8 + ri * (bar_h + gap)
        label = f"{r['base_asset']}/{'合约' if r['market'] == 'swap' else '现货'}"
        parts.append(f'<text class="tick" x="{left - 10}" y="{y + 15}" '
                     f'text-anchor="end">{esc(label)}</text>')
        for k, key in enumerate(("realized_pnl", "unrealized_pnl")):
            v = float(r[key] or 0)
            if abs(v) < 1e-9:
                continue
            x2 = left + (v - lo) / span * plot_w
            bw = abs(x2 - zero_x)
            bx = min(zero_x, x2)
            by = y + k * (bar_h / 2 - 1)
            bh = bar_h / 2 - 2
            fill = "#f2545b" if v > 0 else "#2ecc8f"
            parts.append(f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" '
                         f'height="{bh:.1f}" rx="2" fill="{fill}" opacity="0.9">'
                         f'<title>{esc(label)} {"已实现" if k == 0 else "浮动"} '
                         f'{v:+.4f}U</title></rect>')
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------- 渲染

def fnum(value: Any, digits: int = 4) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):+.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def cls_of(value: Any) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if v > 1e-9:
        return "up"
    if v < -1e-9:
        return "down"
    return ""


def render(data: Dict[str, Any], *, book: int, dsn_hint: str) -> str:
    inst = data["instances"]
    trades = data["trades"]
    equity = data["equity"]
    labels, totals, series = build_series(equity, inst)

    half = len(inst) // 2 if len(inst) >= 6 else len(inst)
    sum_realized = sum(float(r["realized_pnl"] or 0) for r in inst)
    sum_unreal = sum(float(r["unrealized_pnl"] or 0) for r in inst)
    sum_net = sum(float(r["net_pnl"] or 0) for r in inst)
    sum_fee = sum(float(r["fees"] or 0) for r in inst)
    sum_levels = sum(int(r["open_levels"] or 0) for r in inst)
    max_levels = sum(int(r["max_levels"] or 0) for r in inst)
    opens = sum(1 for t in trades if t["action"] == "open")
    closes = sum(1 for t in trades if t["action"] == "close")
    win_closes = sum(1 for t in trades
                     if t["action"] == "close" and float(t["pnl"] or 0) > 0)

    t0 = min((t["trade_ts"] for t in trades), default=None)
    t1 = max((t["trade_ts"] for t in trades), default=None)
    span_min = int((t1 - t0).total_seconds() / 60) if t0 and t1 else 0

    first = inst[0] if inst else {}
    grid_pct = float(first.get("grid_pct") or 0) * 100
    notional = float(first.get("order_notional") or 0)
    lev = first.get("leverage") or 1
    tp_mode = first.get("tp_mode") or "off"
    tp_ladder = first.get("tp_ladder") or ""
    exchange = first.get("exchange") or "—"
    mode_label = first.get("mode_label") or first.get("mode") or "—"

    def time_of(v):
        return v.strftime("%H:%M:%S") if isinstance(v, (dt.datetime, dt.date)) else str(v or "—")

    kpis = [
        ("成交笔数", f"{len(trades)}", f"{opens} 开 / {closes} 平", ""),
        ("已实现盈亏", fnum(sum_realized), "U · 平仓净额落袋", cls_of(sum_realized)),
        ("浮动盈亏", fnum(sum_unreal), f"U · {sum_levels}/{max_levels} 档持仓中", cls_of(sum_unreal)),
        ("合计盈亏", fnum(sum_net), "U · 已实现 + 浮动", cls_of(sum_net)),
        ("手续费", f"{sum_fee:.4f}", "U · 双边 taker 估算", ""),
        ("对账", f"{book} / {len(trades)}", "本地账本 / 数据库", "ok" if book == len(trades) else "warn"),
    ]

    kpi_html = "".join(
        f'<div class="kpi"><div class="k-label">{esc(k)}</div>'
        f'<div class="k-value {c}">{esc(v)}</div>'
        f'<div class="k-sub">{esc(s)}</div></div>'
        for k, v, s, c in kpis
    )

    total_series = [{"name": "合计（10 路）", "values": totals,
                     "color": "#4c8dff", "emphasis": True}]
    chart_total = svg_chart(total_series, x_labels=[time_of(l) for l in labels],
                            height=280, legend=False)

    per_series = [{"name": s["name"], "values": s["values"]} for s in series]
    chart_per = svg_chart(per_series, x_labels=[time_of(l) for l in labels],
                          height=340, legend=True)

    inst_rows = ""
    for r in inst:
        inst_rows += (
            "<tr>"
            f"<td>{esc(r['base_asset'])}/USDT</td>"
            f"<td><span class='tag'>{'合约 ' + str(r['leverage'] or 1) + 'x' if r['market'] == 'swap' else '现货'}</span></td>"
            f"<td class='r'>{r['open_levels'] or 0}/{r['max_levels'] or 0}</td>"
            f"<td class='r'>{r['open_count'] or 0}/{r['close_count'] or 0}</td>"
            f"<td class='r mono'>{fnum(r['realized_pnl'])}</td>"
            f"<td class='r mono {cls_of(r['unrealized_pnl'])}'>{fnum(r['unrealized_pnl'])}</td>"
            f"<td class='r mono {cls_of(r['net_pnl'])}'>{fnum(r['net_pnl'])}</td>"
            f"<td class='r mono'>{float(r['fees'] or 0):.4f}</td>"
            f"<td class='r mono'>{float(r['drawdown_pct'] or 0):.2f}%</td>"
            f"<td>{esc(time_of(r['last_heartbeat']))}</td>"
            "</tr>"
        )

    trade_rows = ""
    for t in trades:
        is_tp = t["action"] == "close" and "止盈" in (t["reason"] or "")
        row_cls = "tp" if is_tp else ("close" if t["action"] == "close" else "")
        act = "止盈平" if is_tp else ("开仓" if t["action"] == "open" else "平仓")
        pnl = fnum(t["pnl"]) if t["action"] == "close" else "—"
        trade_rows += (
            f"<tr class='{row_cls}'>"
            f"<td class='mono'>{t['id']}</td>"
            f"<td>{esc(t['base_asset'])}/<span class='dim'>{'合约' if t['market'] == 'swap' else '现货'}</span></td>"
            f"<td>{act}</td>"
            f"<td class='r'>{t['level_idx']}</td>"
            f"<td class='r mono'>{float(t['price']):,.4f}</td>"
            f"<td class='r mono'>{float(t['qty']):.4f}</td>"
            f"<td class='r mono {cls_of(t['pnl']) if t['action'] == 'close' else ''}'>{pnl}</td>"
            f"<td class='dim small'>{esc(t['reason'] or '')}</td>"
            f"<td class='mono dim'>{esc(time_of(t['trade_ts']))}</td>"
            "</tr>"
        )

    bar_rows = sorted(inst, key=lambda r: float(r["net_pnl"] or 0))
    chart_bars = svg_bars(bar_rows)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>网格实跑报告 · 10 路多币种 · {esc(span_min)} 分钟</title>
<style>
:root {{
  --bg:#0e1116; --bg-soft:#151a22; --panel:#171d26; --panel-2:#1d2531;
  --line:#263040; --text:#e6edf6; --text-dim:#93a1b5; --text-mute:#66748a;
  --up:#f2545b; --down:#2ecc8f; --accent:#4c8dff; --warn:#f0b429;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
}}
* {{ box-sizing: border-box; }}
body {{
  margin:0; padding:28px 24px 60px; background:var(--bg); color:var(--text);
  font:14px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
       "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
}}
.wrap {{ max-width:1040px; margin:0 auto; }}
h1 {{ font-size:21px; margin:0 0 6px; letter-spacing:.2px; }}
.meta {{ color:var(--text-dim); font-size:13px; line-height:1.9; }}
.meta b {{ color:var(--text); font-weight:600; }}
.mono {{ font-family:var(--mono); font-variant-numeric:tabular-nums; }}
.up {{ color:var(--up); }}
.down {{ color:var(--down); }}
.dim {{ color:var(--text-mute); }}
.small {{ font-size:12px; }}
.muted {{ color:var(--text-mute); }}

.kpis {{ display:grid; grid-template-columns:repeat(6, 1fr); gap:10px; margin:20px 0 26px; }}
.kpi {{ background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:12px 14px; }}
.k-label {{ color:var(--text-dim); font-size:12px; }}
.k-value {{ font-size:19px; font-weight:600; font-family:var(--mono); margin:4px 0 2px; letter-spacing:.3px; }}
.k-value.ok {{ color:var(--down); }}
.k-value.warn {{ color:var(--warn); }}
.k-sub {{ color:var(--text-mute); font-size:11.5px; }}

section {{ background:var(--panel); border:1px solid var(--line); border-radius:12px;
           padding:16px 18px 14px; margin-bottom:18px; }}
h2 {{ font-size:14px; margin:0 0 4px; font-weight:600; }}
.hint {{ color:var(--text-mute); font-size:12px; margin:0 0 12px; }}
.chart {{ width:100%; height:auto; display:block; }}
.chart .grid {{ stroke:var(--line); stroke-width:1; }}
.chart .grid.zero {{ stroke:#3b4a60; stroke-width:1.4; }}
.chart .tick {{ fill:var(--text-mute); font-size:10.5px; font-family:var(--mono); }}
.chart .legend {{ fill:var(--text-dim); font-size:10.5px; }}

table {{ width:100%; border-collapse:collapse; font-size:12.5px; }}
th {{ text-align:left; color:var(--text-dim); font-weight:500; font-size:11.5px;
      padding:7px 8px; border-bottom:1px solid var(--line); white-space:nowrap; }}
td {{ padding:6px 8px; border-bottom:1px solid #1f2733; }}
tr:last-child td {{ border-bottom:none; }}
td.r, th.r {{ text-align:right; }}
tbody tr:hover {{ background:#1a212c; }}
tr.tp td {{ background:rgba(242,84,91,.06); }}
.tag {{ display:inline-block; padding:1px 7px; border-radius:999px; font-size:11px;
        background:var(--panel-2); border:1px solid var(--line); color:var(--text-dim); }}
.note {{ color:var(--text-mute); font-size:12px; line-height:1.85; margin-top:10px; }}
.note code {{ font-family:var(--mono); background:var(--panel-2); padding:1px 5px; border-radius:4px; }}
@media (max-width:900px) {{
  .kpis {{ grid-template-columns:repeat(3, 1fr); }}
  body {{ padding:18px 12px 40px; }}
}}
</style>
</head>
<body>
<div class="wrap">
  <h1>网格实跑报告 · 10 路多币种（{esc(exchange)} 行情 · {esc(mode_label)}）</h1>
  <div class="meta">
    <b>{esc(span_min)} 分钟</b> · {esc(time_of(t0))} → {esc(time_of(t1))} ·
    格宽 <b>{grid_pct:.2f}%</b> · 每档 <b>{notional:g}U</b> · 最多 <b>{max_levels // max(len(inst), 1)} 档</b> ·
    杠杆 <b>{lev}x</b> · 止盈口径 <b>{esc(tp_mode)}</b>{(' · 阶梯 ' + esc(tp_ladder)) if tp_ladder else ''}<br>
    数据源：<code>{esc(dsn_hint)}</code>
  </div>

  <div class="kpis">{kpi_html}</div>

  <section>
    <h2>合计净值曲线</h2>
    <p class="hint">10 路实例的净盈亏按快照轮次求和（共 {len(labels)} 轮）。零线以上为盈利。</p>
    {chart_total}
  </section>

  <section>
    <h2>每路净值走势</h2>
    <p class="hint">同一时点各实例的净盈亏。曲线越平说明越少被行情带走；HYPE 两路能看到止盈过后回落的台阶。</p>
    {chart_per}
  </section>

  <section>
    <h2>已实现 vs 浮动（按合计盈亏排序）</h2>
    <p class="hint">左条为已实现盈亏、右条为浮动盈亏，中间竖线是零轴。</p>
    {chart_bars}
  </section>

  <section>
    <h2>实例汇总</h2>
    <table>
      <thead><tr>
        <th>标的</th><th>市场</th><th class="r">持仓档</th><th class="r">开/平</th>
        <th class="r">已实现</th><th class="r">浮动</th><th class="r">合计</th>
        <th class="r">手续费</th><th class="r">回撤</th><th>最后心跳</th>
      </tr></thead>
      <tbody>{inst_rows}</tbody>
    </table>
  </section>

  <section>
    <h2>成交明细（{len(trades)} 笔）</h2>
    <p class="hint">浅红底是逐档止盈平仓。价格为模拟成交价，手续费按双边 taker 计入。</p>
    <table>
      <thead><tr>
        <th>#</th><th>标的</th><th>动作</th><th class="r">档位</th>
        <th class="r">价格</th><th class="r">数量</th><th class="r">盈亏</th>
        <th>原因</th><th>时间</th>
      </tr></thead>
      <tbody>{trade_rows}</tbody>
    </table>
  </section>

  <div class="note">
    对账口径：本地 <code>*.trades.jsonl</code> 是权威记录，MySQL 是可查询的副本。
    本次账本 <b>{book}</b> 行、数据库 <b>{len(trades)}</b> 行，{'一致，落库没有丢数据。' if book == len(trades) else '不一致，说明落库期间进过熔断或报错，需查 sg_event。'}
    <br>生成时间：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ·
    由 <code>report_from_db.py</code> 生成，重跑即覆盖。
  </div>
</div>
</body>
</html>
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="从 MySQL 生成实跑报告")
    ap.add_argument("--dsn", default=os.environ.get("SOLGRID_MYSQL_DSN", ""),
                    help="MySQL DSN，默认读 SOLGRID_MYSQL_DSN")
    ap.add_argument("--out", default=os.path.join("docs", "db-report.html"))
    ap.add_argument("--state-dir", default="state", help="本地账本目录，用于对账")
    args = ap.parse_args()

    if not args.dsn:
        raise SystemExit("没有 DSN：设 SOLGRID_MYSQL_DSN 或传 --dsn")

    data = load_all(args.dsn)
    if not data["instances"]:
        raise SystemExit(f"库里没有实例记录：{args.dsn}")

    book = book_rows(args.state_dir)
    dsn_hint = args.dsn
    if "@" in dsn_hint:  # 不把密码写进报告
        head, tail = dsn_hint.split("@", 1)
        if "://" in head:
            scheme, cred = head.split("://", 1)
            user = cred.split(":", 1)[0]
            dsn_hint = f"{scheme}://{user}:***@{tail}"

    out = args.out
    if os.path.dirname(out):
        os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render(data, book=book, dsn_hint=dsn_hint))

    print(f"报告已生成：{os.path.abspath(out)}")
    print(f"实例 {len(data['instances'])} · 成交 {len(data['trades'])} · "
          f"净值 {len(data['equity'])} · 事件 {len(data['events'])} · 账本 {book}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
