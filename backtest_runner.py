#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backtest_runner.py — 页面「历史 K 线回测」的执行器

做三件事，按顺序：
    1) 用 ccxt 从交易所拉一段历史 K 线（自动分页，单次上限 1000 根）
    2) 落成 CSV（timestamp,open,high,low,close,volume）
    3) 调 backtest.py 跑同一套策略，读回 results/K_bt_*/metrics.csv

为什么单独一个文件：
    拉数据要 import ccxt（重依赖），而控制台在纯观测场景下不该被它绑架。
    分开之后 dashboard.py 只在用户真的点「运行回测」时才加载这里。

为什么回测用 --ohlc hl：
    只用收盘价会把「一根 K 线内的上下波动」抹平，漏掉大量网格成交，
    结果系统性偏悲观。展开成 low→high 是「先跌到最低再涨到最高」的假设，
    结果偏乐观——两个数一起看，真实值在中间。这里默认给乐观的那一侧，
    但返回值里带上 bars 数，用户能判断样本量够不够。
"""

from __future__ import annotations

import csv
import datetime
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

# Binance 单次最多 1000 根；留 500 的余量给其他交易所
PAGE_LIMIT = 1000
# 拉多少根就够分析了：1500 根 1h ≈ 2 个月，够看出震荡/趋势的区别
MAX_BARS = 5000


# 行情源优先级。
# 为什么不是「只用币安」：币安按 IP 属地封锁，新加坡/日本等节点会直接回
# HTTP 451「restricted location」——这不是密钥问题，是合规边界，
# 换代理也未必稳定。回测只需要「历史 OHLCV」，任何一家公开接口都够用，
# 所以按顺序试，谁通用谁；币安放最后，能通就用币安的（与实盘同源最理想）。
DATA_SOURCES = (
    ("okx", "spot"),          # 现货 K 线，无区域限制，历史深
    ("gate", "spot"),
    ("binanceusdm", "swap"),  # 与实盘同源，但受区域限制
    ("binance", "spot"),
)


def _slug(text: str) -> str:
    return "".join(ch for ch in text if ch.isalnum()) or "sym"


def make_client(exchange_id: str, proxy: str = "", market: str = "spot"):
    """造一个只读的 ccxt 客户端（不注入密钥：拉 K 线走公共接口）。"""
    from common import GridConfig, build_ccxt_client
    # 符号形态决定 defaultType：合约要带结算币冒号，否则 ccxt 会去加载现货市场
    symbol = "SOL/USDT:USDT" if market == "swap" else "SOL/USDT"
    cfg = GridConfig(symbol=symbol, base_price=1.0, proxy=proxy or "",
                     exchange=exchange_id)
    return build_ccxt_client(cfg)


def _fetch_paged(ex, symbol: str, timeframe: str, limit: int) -> List[List[float]]:
    """按交易所单次上限翻页，凑够 limit 根（时间升序）。

    关键是「先算起点再往前翻」：
        不带 since 调 fetch_ohlcv，交易所只给「最近 N 根」（N 是它自己的上限，
        OKX 是 300）。等你拿最后一根的下一毫秒当 since 再要，那是未来时间，
        必然返回空 —— 于是永远只能拿到 300 根，用户要 500 也只能拿到 300，
        而且不报错。所以第一次就把 since 设成「limit 根之前」，
        之后沿着时间往后走，直到凑够或交易所没数据了。
    """
    tf_ms = int(ex.parse_timeframe(timeframe) * 1000)
    rows: List[List[float]] = []
    since: Optional[int] = int(time.time() * 1000) - (limit + 2) * tf_ms

    while len(rows) < limit:
        want = min(PAGE_LIMIT, limit - len(rows))
        batch = ex.fetch_ohlcv(symbol, timeframe, since=since, limit=want)
        if not batch:
            break
        if rows and batch[0][0] <= rows[-1][0]:
            batch = batch[1:]              # 去掉与上一页重复的那一根
        if not batch:
            break
        rows.extend(batch)
        since = int(batch[-1][0]) + tf_ms
    return rows[-limit:]
    return rows[-limit:]


def fetch_klines(symbol: str, timeframe: str, limit: int,
                 proxy: str = "") -> Tuple[List[List[float]], str]:
    """依次尝试各个行情源，返回 (K 线, 实际使用的源)。

    返回源名字是为了让页面写清楚「这段数据是从哪来的」：
    币安、OKX、Gate 的成交价差几十个基点，回测结论跟着略微变化，
    不标出来，用户下次换台机器跑出不同数字会以为代码有问题。
    """
    limit = max(100, min(MAX_BARS, int(limit)))
    base_pair = symbol.split(":")[0].strip()
    errors: List[str] = []

    for exchange_id, market in DATA_SOURCES:
        # 现货源用现货符号（SOL/USDT），合约源用合约符号（SOL/USDT:USDT）
        pair = base_pair if market == "spot" else f"{base_pair}:USDT"
        try:
            ex = make_client(exchange_id, proxy, market)
            rows = _fetch_paged(ex, pair, timeframe, limit)
        except Exception as exc:                      # noqa: BLE001
            errors.append(f"{exchange_id}: {type(exc).__name__} {str(exc)[:70]}")
            continue
        if len(rows) >= 50:
            return rows, exchange_id
        errors.append(f"{exchange_id}: 只拿到 {len(rows)} 根")

    raise RuntimeError("所有行情源都失败：" + "；".join(errors))


def write_klines_csv(path: str, rows: List[List[float]]) -> None:
    """落盘成 backtest.py 认得的格式。

    时间戳写成 "YYYY-MM-DD HH:MM:SS"（本地时区）而不是 epoch：
        backtest.py 只是顺序消费价格，不看时间，但人要看。
        排查「这段行情到底是什么时候」时，epoch 需要心算，字符串不用。
    """
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for ts, o, h, l, c, v in rows:
            stamp = datetime.datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d %H:%M:%S")
            writer.writerow([stamp, o, h, l, c, v])


def parse_metrics(path: str) -> List[Dict[str, Any]]:
    """读 metrics.csv，只挑页面要展示的字段。"""
    out: List[Dict[str, Any]] = []
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            def f(key: str, default: float = 0.0) -> float:
                try:
                    return float(row.get(key) or default)
                except (TypeError, ValueError):
                    return default
            out.append({
                "direction": row.get("direction") or "",
                "total_pnl": round(f("total_pnl"), 4),
                "realized": round(f("realized"), 4),
                "unrealized": round(f("unrealized"), 4),
                "fees": round(f("fees"), 4),
                "trades": int(f("trades")),
                "closes": int(f("closes")),
                "win_rate": round(f("win_rate"), 2),
                "return_pct": round(f("return_pct"), 4),
                "max_drawdown_pct": round(f("max_drawdown_pct"), 4),
                "peak_levels": int(f("peak_levels")),
                "peak_exposure": round(f("peak_exposure"), 2),
                "stopped": str(row.get("stopped") or "").lower() == "true",
                "stop_reason": row.get("stop_reason") or "",
            })
    return out


def run_backtest(root: str, prof: Dict[str, Any], timeout: int = 240) -> Dict[str, Any]:
    """完整跑一次：拉数据 -> 落盘 -> 回测 -> 解析结果。

    任何一步失败都抛 RuntimeError（带可读原因），由 dashboard 转成 4xx/5xx。
    """
    symbol = str(prof["symbol"])
    timeframe = str(prof.get("bt_timeframe") or "1h")
    limit = int(prof.get("bt_limit") or 1500)
    proxy = str(prof.get("proxy") or "")
    is_spot = ":" not in symbol

    started = time.time()
    try:
        rows, source = fetch_klines(symbol, timeframe, limit, proxy)
    except Exception as exc:
        raise RuntimeError(f"拉取 K 线失败：{exc}") from exc
    if len(rows) < 50:
        raise RuntimeError(f"只拿到 {len(rows)} 根 K 线，样本太少，无法回测")

    stamp = time.strftime("%Y%m%d_%H%M%S")
    # K_ 前缀：回测的 K 线 CSV 与结果目录归入「K线回测」工作区，
    # 和实盘/测试网产生的数据文件从名字上就分开，不会被误当成行情输入。
    csv_name = f"K_bt_{_slug(symbol)}_{timeframe}_{stamp}.csv"
    csv_path = os.path.join(root, "data", csv_name)
    os.makedirs(os.path.dirname(csv_path), exist_ok=True)
    write_klines_csv(csv_path, rows)

    out_dir = os.path.join(root, "results", f"K_bt_{_slug(symbol)}_{timeframe}_{stamp}")
    # 现货只能做多；合约两个方向都跑，这样「做多做空哪个更合适」有对比。
    direction = "long" if is_spot else "both"
    cmd = [
        sys.executable, os.path.join(root, "backtest.py"),
        "--csv", csv_path,
        "--ohlc", "hl",              # 展开 K 线内部波动，避免漏成交
        "--direction", direction,
        "--symbol", symbol,
        "--grid-pct", f"{prof['grid_pct']:g}",
        "--down", str(prof["grid_down"]),
        "--up", str(prof["grid_up"]),
        "--notional", f"{prof['notional']:g}",
        "--max-levels", str(prof["max_levels"]),
        "--stop-loss", f"{prof['stop_loss']:g}",
        "--out", out_dir,
    ]
    if prof.get("tp_ladder"):
        cmd += ["--tp-ladder", str(prof["tp_ladder"])]
    # 回测要和页面上的实盘参数一一对应，否则「回测很好、实盘亏钱」
    # 里至少有一半是口径不同造成的。口径由 profile 决定（见 _validate）。
    if prof.get("tp_mode"):
        cmd += ["--tp-mode", str(prof["tp_mode"])]
    if prof.get("tp_mode") == "level":
        cmd += ["--tp-level-pct", f"{float(prof.get('tp_level_pct') or 0.003):g}"]

    # 闸门监管线必须小于最大档数，否则 GridConfig 会拒绝启动
    # （「硬上限还没生效，闸门就永远轮不到」）。页面只暴露最大档数，
    # 所以这里按同样的规则推一个：小仓位早点管、大仓位回到默认 30。
    # 这段规则和 dashboard.start() 保持一致，改一处要同时改另一处。
    max_levels = int(prof["max_levels"])
    if max_levels <= 2:
        cmd.append("--no-gate")
    else:
        trigger = min(30, max(2, max_levels // 2))
        cmd += ["--gate-trigger", str(min(trigger, max_levels - 1))]

    try:
        proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"回测超时（{timeout} 秒），请减少 K 线根数")

    results = parse_metrics(os.path.join(out_dir, "metrics.csv"))
    if not results:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-6:]
        raise RuntimeError("回测没有产出结果：" + " | ".join(tail))

    return {
        "symbol": symbol,
        "market": "spot" if is_spot else "swap",
        "timeframe": timeframe,
        "bars": len(rows),
        "from": datetime.datetime.fromtimestamp(rows[0][0] / 1000).strftime("%Y-%m-%d %H:%M"),
        "to": datetime.datetime.fromtimestamp(rows[-1][0] / 1000).strftime("%Y-%m-%d %H:%M"),
        "first_price": round(float(rows[0][4]), 6),
        "last_price": round(float(rows[-1][4]), 6),
        "results": results,
        "source": source,
        "csv": os.path.relpath(csv_path, root),
        "dir": os.path.relpath(out_dir, root),
        "elapsed": round(time.time() - started, 1),
        "exit_code": proc.returncode,
    }
