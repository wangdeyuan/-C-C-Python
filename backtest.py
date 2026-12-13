# -*- coding: utf-8 -*-
"""
backtest.py — 单向网格历史回测器（做多 / 做空，同一套代码）
================================================================================

【这个脚本解决什么问题】

    grid_single.py 能实盘跑，但你不能拿真钱去试参数。
    回测器的作用是：把「一串价格」喂给策略的 step()，跑完统计结果。

    它和实盘用的是同一个 SingleGridBot 类、同一份 GridConfig、同一套成交与
    风控逻辑。这很关键——很多人的回测是另写一份简化版逻辑，回测赚钱、
    实盘亏钱，因为两份代码早就不是一回事了。

【两种数据来源】

    1) 合成行情（不需要任何数据文件，装上依赖就能跑）
        --scenario oscillate / uptrend / downtrend / vshape / random
        用途：验证逻辑、对比做多和做空在同样行情下的结构性差异。

    2) CSV 历史数据（真实回测必须用这个）
        --csv data/sol_1m.csv
        支持的列（列名大小写不敏感，自动探测逗号/制表符分隔）：
            有时间戳      timestamp,time,date,open_time
            有 OHLC       open,high,low,close
            只有收盘价    close  或  price
        没有表头也可以，此时按「第一列是时间、最后一列是价格」猜测。

【为什么默认只用收盘价，不默认用最高/最低价】

    用收盘价跑，会低估「一根 K 线内部穿过多档」的次数（成交变少、利润变低），
    这是偏保守的估计，适合用来判断策略能不能活。
    用最高/最低价跑（--ohlc hl），会按「先跌到最低、再涨到最高」的假设成交，
    成交次数变多、利润变好看，但这是事后诸葛——你无法知道 K 线内部的实际顺序。
    两种都跑一遍，看差多少，才知道结论有多脆弱。

【用法示例】

    # 合成行情，做多和做空各跑一遍并对比
    python backtest.py --scenario oscillate --direction both

    # 用真实 1 分钟 K 线，100 格网格，跑做空
    python backtest.py --csv data/sol_1m.csv --direction short \
        --grid-pct 0.004 --down 50 --up 50 --notional 20 --max-levels 60

    # 批量参数扫描：格宽从 0.2% 到 1%，看哪个最好
    python backtest.py --csv data/sol_1m.csv --sweep-grid 0.002,0.004,0.006,0.01

【回测最容易犯的三个错，本文件都做了规避】

    ① 用「理论最大投入」当收益率分母
       60 档 × 20U = 1200U 是理论最大占用，但一段温和行情里可能只用了 14 档。
       拿 1200U 当分母，收益率会被稀释成 1/4，看起来「不值得做」。
       这里用「峰值档数 × 单格金额」，也就是「这段行情实际要压多少钱」。

    ② 只报「已实现盈亏」，不看期末浮亏
       网格的典型形态是「已实现一路为正，浮亏在期末藏着一大坨」。
       只看已实现会得出「胜率 100% 稳赚」的错觉。
       所以表格里「已实现 / 浮动 / 总盈亏」三列必须一起看。

    ③ 样本首尾相位不对齐
       行情结束停在波峰，浮盈被系统性高估；停在波谷则相反。
       合成行情因此按「整周期」生成，并输出首尾价与极值位置供核对。

风险提示：回测赚钱不等于实盘赚钱。滑点、资金费率、深度不足都没建模。
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import math
import os
import random
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from common import GridConfig, fmt_money, parse_tp_ladder, setup_logger
from grid_single import SingleGridBot


# =============================================================================
# 1. 行情数据来源
# =============================================================================


def gen_oscillate(periods: int = 6, center: float = 150.0, amp: float = 0.08,
                  period: int = 345, noise: float = 0.002, seed: int = 42) -> List[float]:
    """合成震荡行情：正弦主波 + 小幅噪声。

    参数含义：
        periods 完整周期的个数（用周期数而不是总点数，见下面）
        amp     振幅（0.08 = 上下 8%），要覆盖足够多的档位才有反复穿越
        period  一个完整周期的 tick 数
        noise   高频噪声，模拟盘口抖动，避免价格完美卡在档位线上

    为什么参数是「周期数」而不是「总点数」：
        总点数如果取 2000、周期 345，那 2000 / 345 = 5.8 个周期——回放结束
        停在半山腰。第一版就是这么写的，结果同一段行情里做多显示 -38U、
        做空显示 +28U，看起来像「做空更强」，实际上只是因为结尾恰好落在
        下跌段。这种差异 100% 来自终点位置，跟策略好坏毫无关系。
        改成按整周期生成后，起止点都在中枢附近，两个方向才可比。
    """
    rng = random.Random(seed)
    n = max(1, int(periods)) * int(period)
    out: List[float] = []
    for i in range(n):
        wave = amp * math.sin(2 * math.pi * i / period)
        out.append(center * (1 + wave + rng.gauss(0, noise)))
    return out


def gen_trend(n: int = 2000, start: float = 150.0, total_pct: float = -0.30,
              noise: float = 0.0015, seed: int = 7) -> List[float]:
    """合成单边趋势行情。

    用「等比步进」而不是「等差」：每 tick 乘同一个系数，
    这样总涨跌幅和 n 无关，改步数不会顺手改掉波动幅度。
    """
    rng = random.Random(seed)
    step = (1.0 + total_pct) ** (1.0 / max(1, n - 1))
    out: List[float] = []
    price = start
    for _ in range(n):
        price *= step
        out.append(price * (1 + rng.gauss(0, noise)))
    return out


def gen_vshape(n: int = 1600, start: float = 150.0, depth: float = -0.20,
               seed: int = 11) -> List[float]:
    """合成 V 型反转：先跌 depth，再原路涨回来。

    这个场景专门用来测「低位停手」的代价：
    闸门或止损让你在低位不买/清仓，反弹时手里没货，少赚的就是这项的成本。
    """
    rng = random.Random(seed)
    half = n // 2
    down = gen_trend(half, start, depth, seed=seed)
    low = down[-1]
    up = gen_trend(n - half, low, -depth / (1 + depth), seed=seed + 1)
    return down + up


def gen_random(n: int = 2000, start: float = 150.0, vol: float = 0.004,
               drift: float = 0.0, seed: int = 2024) -> List[float]:
    """合成对数随机游走。用来做「无行情假设」的兜底测试。

    对照用途：如果一个策略在纯随机行情里也能稳定赚钱，
    那大概率是回测代码有 bug（比如漏了手续费、或者用了未来数据）。
    """
    rng = random.Random(seed)
    out: List[float] = []
    price = start
    for _ in range(n):
        price *= (1.0 + drift + rng.gauss(0, vol))
        out.append(price)
    return out


SCENARIOS = {
    "oscillate": ("震荡（±8%，6 个整周期）", lambda: gen_oscillate()),
    "uptrend": ("单边上涨（+40%）", lambda: gen_trend(total_pct=0.40)),
    "downtrend": ("单边下跌（-30%）", lambda: gen_trend(total_pct=-0.30)),
    "vshape": ("V 型反转（-20% 再涨回）", lambda: gen_vshape()),
    "random": ("随机游走（无趋势）", lambda: gen_random()),
}


def _to_float(text: str) -> Optional[float]:
    """把单元格转成 float。转不了时返回 None，让调用方决定怎么处理。

    不用 float() 直接包 try 到处写，是因为 CSV 里常见空字符串、
    'null'、'-' 这些占位符，散落在各个解析分支里很容易漏掉一处。
    """
    if text is None:
        return None
    s = str(text).strip().replace(",", "")   # 去掉千分位逗号
    if not s or s.lower() in ("null", "none", "na", "n/a", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def load_csv_prices(path: str, price_col: Optional[str] = None,
                    ohlc_mode: str = "close") -> Tuple[List[float], str]:
    """从 CSV 读取价格序列。

    返回 (价格列表, 说明文本)。说明文本会打进日志，方便确认「到底读的是哪一列」。

    自动探测逻辑（按优先级）：
        1) --price-col 指定了就用它
        2) 有 close 列就用 close
        3) 有 price 列就用 price
        4) 都没有：取「能转成浮点的最右一列」——交易所导出的 CSV 通常
           价格在右边，时间是左边，这个启发式命中率很高
    """
    if not os.path.exists(path):
        raise SystemExit(f"数据文件不存在: {path}")

    # newline="" 是 csv 模块的官方要求，避免 Windows 下的 \r\n 被拆成空行
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        # 先嗅探分隔符。交易所导出的文件有逗号也有制表符，硬编码 ',' 会读成一整列
        sample = fh.read(8192)
        fh.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
        except csv.Error:
            dialect = csv.excel

        reader = csv.reader(fh, dialect)
        rows = list(reader)

    if not rows:
        raise SystemExit(f"数据文件为空: {path}")

    header = [h.strip().lower() for h in rows[0]]
    has_header = any(not _is_number(h) for h in header)

    # ---- 定位价格列 ----
    col_idx: int
    desc: str
    if has_header:
        lower = {name: i for i, name in enumerate(header)}
        if price_col and price_col.lower() in lower:
            col_idx = lower[price_col.lower()]
            desc = f"列 {price_col}"
        elif "close" in lower:
            col_idx = lower["close"]
            desc = "列 close"
        elif "price" in lower:
            col_idx = lower["price"]
            desc = "列 price"
        elif "last" in lower:
            col_idx = lower["last"]
            desc = "列 last"
        else:
            # 从右往左找第一个「大部分行都能转成数字」的列
            col_idx = _guess_price_column(rows[1:], len(header))
            desc = f"自动探测第 {col_idx + 1} 列（列名 {header[col_idx]!r}）"
        data_rows = rows[1:]
    else:
        # 没有表头：同样从右往左猜
        col_idx = _guess_price_column(rows, len(rows[0]))
        desc = f"无表头，自动探测第 {col_idx + 1} 列"
        data_rows = rows

    prices: List[float] = []
    for row in data_rows:
        if len(row) <= col_idx:
            continue
        value = _to_float(row[col_idx])
        if value is None or value <= 0:
            continue   # 跳过空行 / 异常行，不要让一行脏数据毁掉整个回测
        prices.append(value)

    if len(prices) < 10:
        raise SystemExit(f"有效价格只有 {len(prices)} 条，太少，无法回测: {path}")

    desc += f"，共 {len(prices)} 条"
    if ohlc_mode == "hl" and has_header and "high" in header and "low" in header:
        desc += "（注意：--ohlc hl 需要高低价，本函数未展开，见 expand_hl）"

    return prices, desc


def _is_number(text: str) -> bool:
    """判断一个字符串是不是数字，用于区分「表头行」和「数据行」。"""
    return _to_float(text) is not None


def _guess_price_column(rows: Sequence[Sequence[str]], ncols: int) -> int:
    """从右往左找最像价格的那一列。

    判定标准：非空单元格里，能转成数字的比例超过 80%，且数值量级像价格
    （大于 0.01，避免选中成交量占比之类的小数列）。
    """
    for idx in range(ncols - 1, -1, -1):
        nums = [_to_float(r[idx]) for r in rows if len(r) > idx]
        vals = [v for v in nums if v is not None]
        if not vals:
            continue
        ratio = len(vals) / max(1, len(nums))
        if ratio < 0.8:
            continue
        if sum(1 for v in vals if v > 0.01) / len(vals) < 0.8:
            continue
        return idx
    return ncols - 1   # 实在猜不出来，就用最后一列，并在日志里报出来


def expand_hl(path: str, price_col: str = "close") -> List[float]:
    """把 OHLC 数据展开成「每根 K 线喂 low 再喂 high」的价格序列。

    为什么要展开而不是直接用 close：
        网格是靠「穿越档位」成交的。如果一根 15 分钟 K 线从 150 跌到 145
        又收回 149，只用 close（149）会认为什么都没发生，漏掉 3 次买入。
        展开成 low→high 之后，这根 K 线的内部波动被模拟出来了。

    代价（必须知道）：
        这是「先跌到最低再涨到最高」的假设。如果实际情况是先涨后跌，
        真实成交顺序和我们模拟的完全相反，利润会被系统性高估。
        所以结论要打折看：展开后的数字是「上界」，只用 close 是「下界」。

    第三步追加 close 的原因：
        展开成 low→high 之后，最后一笔停在「最高价」上，下一根 K 线的 open
        可能远低于这个价，会造成一次凭空的价格跳空，多算一笔穿越。
        补一个 close 收尾，让序列末端回到真实收盘价，跨 K 线才连续。
    """
    if not os.path.exists(path):
        raise SystemExit(f"数据文件不存在: {path}")

    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        # DictReader 的 fieldnames 大小写取决于文件，先做一个映射
        fields = {f.lower().strip(): f for f in (reader.fieldnames or [])}
        if "high" not in fields or "low" not in fields:
            raise SystemExit("--ohlc hl 需要 CSV 里有 high 和 low 两列")

        out: List[float] = []
        for row in reader:
            low = _to_float(row.get(fields["low"]))
            high = _to_float(row.get(fields["high"]))
            close = _to_float(row.get(fields.get("close", ""), ""))
            if low is None or high is None or low <= 0 or high <= 0:
                continue
            out.append(low)
            out.append(high)
            if close is not None and close > 0:
                out.append(close)   # 收盘价收尾，保证下一根 K 线起点连续
    return out


# =============================================================================
# 2. 回测核心
# =============================================================================


def run_backtest(prices: List[float], cfg: GridConfig) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """跑一遍回测，返回 (统计字典, 逐笔成交明细)。

    这里刻意「不打印任何东西」（日志由 cfg 控制），
    因为参数扫描时要跑几十上百次，中间输出会把真正要看的结果淹掉。

    为什么把统计口径全部收在这一个函数里：
        main、参数扫描、以后的批量任务都调用它。如果各处自己算一遍，
        迟早出现「表格里显示的收益率」和「CSV 里的收益率」不一致，
        而这种不一致极难察觉，会让后面所有结论都建立在错数字上。
    """
    bot = SingleGridBot(cfg)
    for price in prices:
        bot.step(price)

    s = bot.summary()
    closes = bot.state["close_count"]
    opens = bot.state["open_count"]

    # 收益率分母用「实际最大占用」而不是理论最大占用：
    # 一个只用了 5 档就停止的策略，用 60 档的名义本金去算收益率，
    # 会显得极度平庸，误导判断。这里按「峰值档数 × 单格金额」算。
    used_capital = max(1.0, bot.state["peak_levels"] * cfg.order_notional)
    return_pct = s["total"] / used_capital * 100 if used_capital else 0.0

    metrics = {
        # ---- 基础信息：用来复现和分组 ----
        "direction": cfg.direction,        # long / short
        "scenario": "",                    # 由调用方填
        "ticks": bot.tick,                 # 处理了多少个价格点
        "start_price": prices[0] if prices else 0.0,
        "end_price": prices[-1] if prices else 0.0,
        "price_change_pct": ((prices[-1] / prices[0] - 1) * 100) if prices else 0.0,

        # ---- 盈亏三件套：必须一起看，单独看任何一个都会被误导 ----
        "total_pnl": s["total"],           # 合计 = 已实现 + 浮动，等于「现在全平能拿多少」
        "realized": s["realized"],         # 已平仓落袋，扣过开平两次手续费
        "unrealized": s["unrealized"],     # 期末还压着的浮盈亏，价格一变就变
        "fees": s["fees"],                 # 累计手续费，用来判断格宽是不是设太薄
        "fee_ratio_of_pnl": (s["fees"] / abs(s["total"]) * 100) if s["total"] else 0.0,

        # ---- 成交结构：为什么赚/为什么亏，看这几列 ----
        "trades": bot.state["trades"],     # 总成交笔数（开 + 平）
        "tp_closes": bot.state.get("tp_closes", 0),   # 其中由分段止盈平掉几档
        "opens": opens,                    # 开仓格数
        "closes": closes,                  # 平仓格数
        "wins": bot.wins,                  # 净利 >= 0 的平仓次数
        "losses": bot.losses,
        # 胜率在网格里通常是 100%（除非触发止损），这不是策略好，是「止盈很薄、
        # 亏损不兑现」的记账假象。所以胜率必须和「最大回撤」一起看才成立。
        "win_rate": (bot.wins / closes * 100) if closes else 0.0,
        "avg_pnl_per_close": (s["realized"] / closes) if closes else 0.0,
        "peak_levels": bot.state["peak_levels"],   # 历史最大同时持仓档数

        # ---- 风险口径：这才是决定「能不能拿住」的部分 ----
        "peak_exposure": bot.state["peak_levels"] * cfg.order_notional,  # 最坏要压多少钱
        "used_capital": used_capital,      # 收益率分母（实际峰值占用，不是理论上限）
        "return_pct": return_pct,
        "max_drawdown": bot.max_drawdown,  # 过程中最疼的那一刻，不是最后亏多少
        "max_drawdown_pct": bot.max_drawdown_pct * 100,
        "stopped": bot.state["stopped"],   # 是否触发过止损停机
        "stop_reason": bot.state["stop_reason"],
        "gate_pauses": bot.gate.pause_count,   # 闸门介入次数，0 表示闸门没起作用
        "open_levels_end": len(bot.state["positions"]),  # 期末还持着几档（浮亏未兑现）
    }
    return metrics, bot.trade_log


# =============================================================================
# 3. 输出
# =============================================================================


def print_report(title: str, rows: List[Dict[str, Any]]) -> None:
    """打印一组回测结果。列的选择围绕「这个策略能不能活」来定。

    为什么纯文本、不用颜色：
        输出会 tee 到 .txt 文件，也会贴进 issue 和聊天窗口。
        带 ANSI 颜色的文本在文件里是一堆 ^[[32m 转义符，grep 起来很痛苦。
        对齐靠固定宽度格式化（:>10 之类），在任何等宽字体下都整齐。
    """
    print()
    print("=" * 112)
    print(f"  {title}")
    print("=" * 112)

    # 列的含义（按重要性排序）：
    #   总盈亏   —— 已实现 + 浮动，等价于「此刻全平能拿回多少」
    #   已实现   —— 落袋部分，扣了双边手续费
    #   浮动     —— 期末仍持仓的账面盈亏，负得很厉害说明「赚的是账面、压的是资金」
    #   手续费   —— 累计成本，占总盈亏超过 50% 就说明格宽太薄
    #   胜率     —— 网格通常接近 100%，因为止盈薄、亏损靠浮亏藏着，别单看
    #   单笔均值 —— 平均每笔平仓净利，小于 0 说明「越做越亏」，格宽或费率有问题
    #   峰值档   —— 最坏情况同时开几档，直接对应要压多少钱
    #   峰值敞口 —— 峰值档 × 单格金额，这才是真正的风险金额
    #   最大回撤 —— 按每 tick 净值算的「过程中最疼的一刻」
    #   收益率   —— 总盈亏 / 峰值敞口，不是 / 总资产
    head = (f"  {'方向':<6}{'总盈亏':>10}{'已实现':>10}{'浮动':>10}{'手续费':>9}"
            f"{'成交':>7}{'胜率':>8}{'单笔均值':>10}{'峰值档':>7}"
            f"{'峰值敞口':>11}{'最大回撤':>11}{'收益率':>9}")
    print(head)
    print("  " + "-" * 108)
    for r in rows:
        print(
            f"  {r['direction']:<6}"
            f"{r['total_pnl']:>+10.2f}{r['realized']:>+10.2f}{r['unrealized']:>+10.2f}"
            f"{r['fees']:>9.2f}{r['trades']:>7d}{r['win_rate']:>7.1f}%"
            f"{r['avg_pnl_per_close']:>+10.3f}{r['peak_levels']:>7d}"
            f"{r['peak_exposure']:>10.0f}U{r['max_drawdown']:>11.2f}"
            f"{r['return_pct']:>+8.1f}%"
        )
    print("  " + "-" * 108)

    for r in rows:
        flags = []
        if r["stopped"]:
            flags.append(f"已止损({r['stop_reason']})")
        if r["gate_pauses"]:
            flags.append(f"闸门暂停 {r['gate_pauses']} 次")
        if r["open_levels_end"]:
            flags.append(f"期末仍持 {r['open_levels_end']} 档（浮亏未兑现）")
        if flags:
            print(f"  {r['direction']}: " + "；".join(flags))
    print("=" * 112)


def export_csv(path: str, rows: List[Dict[str, Any]]) -> None:
    """把结果写成 CSV。追加模式，方便多次回测累积成一张大表做参数分析。

    两个细节：
        1) 追加前先判断文件是否存在，只在第一次写表头。每次都写表头的话，
           pandas 读进来会把第二行表头当成数据行。
        2) utf-8-sig 带 BOM，Windows 上用 Excel 双击打开中文列名不会乱码。
           如果用 utf-8，Excel 会把它当 ANSI 解码，中文全变问号。
    """
    if not rows:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fields = list(rows[0].keys())
    exists = os.path.exists(path)
    # utf-8-sig：带 BOM，Windows 上用 Excel 打开中文表头不会乱码
    with open(path, "a", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        if not exists:
            writer.writeheader()
        for row in rows:
            writer.writerow(row)


def export_trades(path: str, bot_trades: List[Dict[str, Any]]) -> None:
    """导出逐笔成交明细。用来画资金曲线、算持仓时长分布、找出异常单。

    为什么用覆盖写（"w"）而不是追加：
        每笔明细属于「某一次回测」，两次回测的明细混在一个文件里，
        画出来的资金曲线会把两段行情接在一起，完全是错的。
        汇总表（metrics.csv）才用追加——那里每一行自带 scenario 字段，
        追加正好累积成一张可筛选的大表。

    pnl 列只有平仓那笔才有值（开仓记 0），因为开仓那一刻还没产生盈亏。
    这样按 tick 累加 pnl 就能得到已实现盈亏曲线。
    """
    if not bot_trades:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(bot_trades[0].keys()))
        writer.writeheader()
        writer.writerows(bot_trades)


def make_config(args: argparse.Namespace, direction: str) -> GridConfig:
    """按回测场景构造配置。

    和 grid_single.build_config 的区别：
        这里强制 offline=True（绝不联网）、state_file=None（绝不读写实盘状态）、
        monitor_thread=False（回测里线程只会拖慢速度）。
        这三条是回测器最容易犯的错：一不小心把回测结果写进了实盘状态文件，
        下次实盘启动直接读到一堆不存在的持仓。
    """
    return GridConfig(
        symbol=args.symbol,
        tp_ladder=parse_tp_ladder(getattr(args, "tp_ladder", "") or ""),
        tp_mode=getattr(args, "tp_mode", "level") or "level",
        tp_level_pct=getattr(args, "tp_level_pct", 0.003),
        tp_step_pct=getattr(args, "tp_step_pct", 0.02),
        tp_step_levels=getattr(args, "tp_step_levels", 2),
        # 回测用 CSV，连不到交易所，所以按市场取保守值：
        #   合约 0.05%（gate/binance taker 一致）
        #   现货 0.20%（gate 现货 taker；binance 是 0.10%，取更保守的那个）
        # 显式 --fee-rate 优先。宁可回测算得保守，也不要给出一条
        # 实盘永远达不到的漂亮曲线。
        fee_rate=(getattr(args, "fee_rate", None)
                  or (0.002 if ":" not in args.symbol else 0.0005)),
        fee_rate_auto=False,
        # 回测是研究工具，要能扫 0.05% 这种薄格宽做对照实验；
        # 实盘/模拟盘才必须拦住。放开时会打 warning，不会静默通过。
        allow_thin_grid=True,
        offline=True,
        dry_run=True,
        state_file=None,
        base_price=args.base_price or 0.0,
        grid_pct=args.grid_pct,
        grid_count_down=args.down,
        grid_count_up=args.up,
        order_notional=args.notional,
        max_open_levels=args.max_levels,
        # 杠杆固定 1：网格的盈亏比例和杠杆无关（同样 500U 敞口，3x 和 1x 的
        # 盈亏金额一样），杠杆只改变保证金占用和爆仓距离。
        # 回测里把杠杆当 1，算出来的数字就是「敞口本身的盈亏」，不会混入强平逻辑。
        leverage=1,
        stop_loss_pct=args.stop_loss,
        take_profit_ratio=args.take_profit,
        # 回测不睡觉。实盘里 poll_interval 决定「多久看一次价格」，
        # 回测里价格是逐个喂进来的，等待没有意义，设 0 纯粹是语义正确。
        poll_interval=0.0,
        direction=direction,
        log_dir=args.log_dir,
        log_file="" if not args.log else None,
        log_level="INFO" if args.log else "ERROR",
        log_console=bool(args.verbose),
        log_every_ticks=1,
        # 不落盘：回测跑几万 tick，每个 tick 都存状态会让速度慢十倍，
        # 而且回测状态写进 state 文件本身就是事故（见函数文档）
        snapshot_every=0,
        monitor_enabled=not args.no_gate,
        monitor_buy_trigger=args.gate_trigger,
        monitor_min_sell_ratio=args.gate_ratio,
        monitor_resume_ratio=args.gate_resume,
        monitor_thread=False,
    )


def count_swings(prices: List[float], thresh: float = 0.03) -> int:
    """数一数这段行情「来回摆了」几次（zigzag 折返段数）。

    为什么要这个指标：
        V 型反转和「六轮来回震荡」的折返幅度可能一样大，
        但前者是单次大折返（只有 2 段），后者是反复摆动（10 段以上）。
        对网格来说是两种完全不同的环境：前者只在末尾反转一次，
        后者每一轮都在给你送成交。用折返段数就能区分开。

    实现：维护一个「当前极值」，价格从极值反向移动超过 thresh 就记一段。
        thresh=3% 是为了过滤噪声——网格格宽通常 0.4%，1% 的抖动不算一段。
    """
    if len(prices) < 2:
        return 0
    legs = 0
    ext = prices[0]          # 当前极值
    direction = 0            # 1 = 上行段, -1 = 下行段, 0 = 未定（按上行段处理）

    # 关键：必须先「用上一轮的极值」判断是否反转，反转后才更新极值。
    # 如果把极值更新和反转判断写在同一个 if/elif 链里，会出现
    # 「ext 刚被更新成当前价，紧接着又拿当前价和 ext 比」的情况，
    # 差值永远是 0，永远判不出反转——第一版就是这么写的，结果恒返回 0。
    for p in prices[1:]:
        if direction >= 0:
            if p > ext:
                ext = p                      # 继续创新高，上行段延续
            elif p <= ext * (1 - thresh):
                legs += 1                    # 从高点回撤超过阈值 -> 记为一段
                direction = -1
                ext = p
        else:
            if p < ext:
                ext = p                      # 继续创新低，下行段延续
            elif p >= ext * (1 + thresh):
                legs += 1                    # 从低点反弹超过阈值 -> 记为一段
                direction = 1
                ext = p
    return legs


def describe_market(prices: List[float]) -> Tuple[str, str]:
    """描述一段行情的「路径形态」，返回 (一行事实描述, 形态代码)。

    为什么必须看路径而不只看首尾涨跌幅：
        一段 150 -> 115 -> 141 的行情，首尾只跌了 5%，
        但做空会在 115 反弹到 141 的过程中开出一堆逆势空单，最后大亏。
        只看「净跌 5%」就会得出「这段行情做空该赚」的错误预期，
        然后怀疑是代码有 bug。网格赚的是「路径」，不是「端点」。

    形态代码：
        flat  窄幅横盘（振幅 < 6%）
        down  单边下跌（净跌 > 10% 且趋势效率 >= 0.35）
        up    单边上涨（净涨 > 10% 且趋势效率 >= 0.35）
        v     大幅折返（从极值折返超过振幅的 45%，且折返不超过 3 段）
        osc   宽幅震荡（其余情况）

    判定为什么不看「折返段数」多少：
        真实数据里折返段数永远偏多——103 天 15m 的 SOL 有 84 段折返，
        但同期是 -43.75% 的下跌。用段数判震荡，长周期趋势行情全会误判成震荡。
        所以改用「趋势效率 = |净涨跌| / 振幅」，段数只作为标签里的补充信息。

    为什么要同时给「事实数字」和「形态标签」：
        标签是给人快速抓重点用的，但标签一定会错判边界情况（比如六轮震荡
        和单次 V 型在振幅上可能一样）。把首尾价、极值位置、折返幅度一起打出来，
        看的人可以自己复核——只给标签的话，错了你也不知道。

    为什么用「折返幅度」而不是「最高点/最低点的先后顺序」判断 V 型：
        加了噪声之后，最高点经常落在序列最后几根上（噪声刚好顶一下），
        用先后顺序判断会把一个标准的 V 型识别成「宽幅震荡」。
        折返幅度对噪声不敏感，稳定得多。
    """
    first, last = prices[0], prices[-1]
    lo, hi = min(prices), max(prices)
    change = (last / first - 1) * 100
    span = (hi - lo) / first * 100
    lo_pos = prices.index(lo) / max(1, len(prices) - 1) * 100
    hi_pos = prices.index(hi) / max(1, len(prices) - 1) * 100
    rebound = (last / lo - 1) * 100 if lo > 0 else 0.0
    fallback = (1 - last / hi) * 100 if hi > 0 else 0.0

    swings = count_swings(prices)

    # 趋势效率 = 净涨跌占振幅的比例，取值 0~1。
    #   1.0 表示「一路直着走，中途不回头」，0 表示「绕了一大圈回到原点」。
    # 这是判断「有方向」还是「纯震荡」最稳的指标，比折返段数可靠得多——
    # 真实数据里折返段数永远很多（103 天 15m 数据有 84 段折返），
    # 如果用「折返段数 >= 4 就判震荡」，任何长周期趋势行情都会被判成震荡。
    # 第一版就是这么写的，结果 -43.75% 的行情被标成「宽幅震荡」，
    # 然后结论里写「两个方向收益接近」，而表里是 -330U vs +131U，自相矛盾。
    efficiency = abs(change) / span if span > 0 else 0.0

    if span < 6:
        key, label = "flat", "窄幅横盘"
    elif change <= -10 and efficiency >= 0.35:
        # 跌得多、而且跌得「有效率」，不管中间折返几次，本质是下行
        key, label = "down", f"单边下跌（{swings} 段折返）"
    elif change >= 10 and efficiency >= 0.35:
        key, label = "up", f"单边上涨（{swings} 段折返）"
    elif max(rebound, fallback) >= span * 0.45 and swings <= 3:
        # 只折返一两次又回到极值附近，才是真正的 V 型；折返很多次的是震荡
        key, label = "v", "大幅折返"
    else:
        key, label = "osc", f"宽幅震荡（{swings} 段折返）"

    detail = (
        f"净涨跌 {change:+.2f}%，区间振幅 {span:.1f}%，趋势效率 {efficiency:.2f}，"
        f"形态={label}"
        f"（最低点在 {lo_pos:.0f}% 处、最高点在 {hi_pos:.0f}% 处；"
        f"末价较最低点 {rebound:+.1f}%，较最高点 {-fallback:+.1f}%）"
    )
    return detail, key


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="SOL 单向网格回测器（做多 / 做空）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    # 参数按用途分组，`--help` 输出会分块显示，比一长串平铺好找得多
    src = p.add_argument_group("数据来源")
    src.add_argument("--csv", help="历史数据 CSV 路径；不给则用 --scenario 合成行情")
    src.add_argument("--price-col", help="价格列名，默认自动探测")
    src.add_argument("--ohlc", choices=("close", "hl"), default="close",
                     help="close=只用收盘价（保守）；hl=每根 K 线展开 low→high（乐观）")
    src.add_argument("--scenario", choices=tuple(SCENARIOS.keys()), default="oscillate",
                     help="无 CSV 时使用哪种合成行情")

    strat = p.add_argument_group("策略参数")
    strat.add_argument("--direction", choices=("long", "short", "both"), default="both",
                       help="both=同一段行情分别跑多空并对比")
    strat.add_argument("--base-price", type=float, default=0.0,
                       help="网格基准价；0 表示用第一根价格")
    strat.add_argument("--grid-pct", type=float, default=0.0015,
                       help="格宽（0.0015=0.15%%，需 ≥2× 往返手续费才有正收益）")
    strat.add_argument("--fee-rate", type=float, default=None,
                       help="单边 taker 费率；不给则按市场取保守值（合约 0.05%%、现货 0.20%%）")
    strat.add_argument("--down", type=int, default=50, help="下方档数")
    strat.add_argument("--up", type=int, default=50, help="上方档数")
    strat.add_argument("--notional", type=float, default=20.0, help="单格金额 USDT")
    strat.add_argument("--max-levels", type=int, default=60, help="最大持仓档数")
    strat.add_argument("--symbol", default="SOL/USDT:USDT",
                        help="ccxt 符号；不带冒号=现货（只能做多），带冒号=U 本位合约")
    strat.add_argument("--stop-loss", type=float, default=0.15, help="价格止损比例")
    strat.add_argument("--tp-ladder", default="",
                        help="分段止盈阶梯，如 5:30,10:30,15:100（留空=不启用）")
    strat.add_argument("--tp-mode", default="level", choices=("avg", "level", "step"),
                       help="止盈触发口径：level 每档各自（默认）/ avg 整体浮盈率 / step 价格阶梯")
    strat.add_argument("--tp-level-pct", type=float, default=0.003,
                       help="tp-mode=level 时单档收益率触发线，0.003=0.3%%")
    strat.add_argument("--tp-step-pct", type=float, default=0.02,
                       help="tp-mode=step 时每涨多少触发一批，0.02=2%%")
    strat.add_argument("--tp-step-levels", type=int, default=2,
                       help="tp-mode=step 时每批减几档")
    strat.add_argument("--take-profit", type=float, default=0.0, help="整体止盈比例，0=不启用")

    gate = p.add_argument_group("开仓闸门")
    gate.add_argument("--no-gate", action="store_true", help="关闭闸门（对照组）")
    gate.add_argument("--gate-trigger", type=int, default=30, help="开仓到多少格开始监管")
    gate.add_argument("--gate-ratio", type=float, default=0.66, help="去化率低于此值暂停")
    gate.add_argument("--gate-resume", type=float, default=0.75, help="去化率回升到此值恢复")

    out = p.add_argument_group("输出")
    out.add_argument("--out", default="results", help="结果目录（CSV 报告）")
    out.add_argument("--log", action="store_true", help="把回测过程写成日志文件")
    out.add_argument("--log-dir", default="logs", help="日志目录")
    out.add_argument("--verbose", "-v", action="store_true", help="成交也打到控制台")
    out.add_argument("--sweep-grid", help="参数扫描：逗号分隔的多个格宽，如 0.002,0.004,0.006")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    # ---- 1. 准备价格序列 ----
    if args.csv:
        if args.ohlc == "hl":
            prices = expand_hl(args.csv, args.price_col or "close")
            source_desc = f"{args.csv}（OHLC 展开 low→high，共 {len(prices)} 个点）"
        else:
            prices, desc = load_csv_prices(args.csv, args.price_col, args.ohlc)
            source_desc = f"{args.csv}（{desc}）"
        title = f"历史数据回测 — {source_desc}"
    else:
        label, factory = SCENARIOS[args.scenario]
        prices = factory()
        title = f"合成行情回测 — {label}（{len(prices)} 个价格点）"

    if not prices:
        print("没有可用价格数据", file=sys.stderr)
        return 1

    # 基准价默认为第一根价格。用示例里的 150 去跑一段 80 块钱的行情，
    # 网格会整体落在价格上方，一笔都不会成交——这种「空跑」很难一眼看出来。
    #
    # 为什么不做成「自动居中到行情的中间价」：
    #   实盘开网格时你只能以「当前价」为锚，没法用未来才知道的中间价。
    #   回测必须复刻这个约束，否则会凭空多出一段「一开始就踩在最优位置」的优势，
    #   这种未来函数是最隐蔽的回测作弊。
    if not args.base_price:
        args.base_price = prices[0]

    log = setup_logger("backtest", level=30, log_file=None, console=False)

    print(title)
    print(f"价格区间 [{min(prices):.4f}, {max(prices):.4f}]  "
          f"首 {prices[0]:.4f} → 末 {prices[-1]:.4f}")
    shape_desc, shape_key = describe_market(prices)
    print(shape_desc)

    # both 的含义：同一段行情、同一套参数，只把 direction 换掉跑两次。
    #   只有价格序列和其余参数完全一致，差异才能 100% 归因于方向。
    #   这也是为什么两个方向共用同一个 prices 列表对象——不是省钱，是保证一致。
    directions = ["long", "short"] if args.direction == "both" else [args.direction]
    # 现货没有借币做空通道：跑 "short" 只会得到一段「凭空做空」的假收益。
    # 这里静默剔除而不是报错退出——用户点「回测」时想看的本来就是
    # 「这个币在现货下能不能赚钱」，直接给出多单结果比让他改参数更省事。
    if ":" not in args.symbol:
        dropped = [d for d in directions if d != "long"]
        if dropped:
            print(f"注意：{args.symbol} 是现货，跳过做空方向（现货不能做空）")
        directions = ["long"]

    # ---- 2. 参数扫描分支 ----
    if args.sweep_grid:
        # 参数扫描只动 grid_pct 一个变量。
        #   一次改多个参数（格宽 + 档数 + 单格金额）时，结果变了根本不知道是谁起的作用，
        #   这是做参数实验最基础也最常被违反的纪律。
        #   格宽是最敏感的参数，所以先扫它；有结论了再扫 order_notional。
        grid_list = [float(x) for x in args.sweep_grid.split(",") if x.strip()]
        rows: List[Dict[str, Any]] = []
        for g in grid_list:
            for d in directions:
                cfg = make_config(args, d)
                cfg = dataclasses.replace(cfg, grid_pct=g)
                r, _trades = run_backtest(prices, cfg)
                r["scenario"] = f"grid={g:.4f}"
                r["direction"] = f"{d}@{g * 100:.1f}%"
                rows.append(r)
                log.info("sweep grid=%.4f dir=%s pnl=%.4f", g, d, r["total_pnl"])
        print_report("格宽参数扫描（同一段行情，只改格宽）", rows)
        export_csv(os.path.join(args.out, "sweep_grid.csv"), rows)
        return 0

    # ---- 3. 常规回测 ----
    # rows 收集所有方向的结果用于一次性打印；trade_dumps 留逐笔明细用于导出。
    # 为什么不边跑边打印：两个方向要并排比较，先跑完再统一排版才不会错位。
    rows: List[Dict[str, Any]] = []
    trade_dumps: Dict[str, List[Dict[str, Any]]] = {}

    for d in directions:
        cfg = make_config(args, d)
        metrics, bot_trades = run_backtest(prices, cfg)
        metrics["scenario"] = args.scenario if not args.csv else "csv"
        rows.append(metrics)
        trade_dumps[d] = bot_trades
        log.info("%s 回测完成：pnl=%.4f trades=%d", d, metrics["total_pnl"], metrics["trades"])


    print_report("回测结果（同一段行情，做多 vs 做空）" if len(rows) > 1 else "回测结果", rows)

    # ---- 4. 落盘 ----
    os.makedirs(args.out, exist_ok=True)
    export_csv(os.path.join(args.out, "metrics.csv"), rows)
    for d, trades in trade_dumps.items():
        export_trades(os.path.join(args.out, f"trades_{d}.csv"), trades)

    print(f"\n结果已写入 {os.path.abspath(args.out)}/metrics.csv"
          f"（成交明细 trades_long.csv / trades_short.csv）")

    # ---- 5. 一句结论 ----
    if len(rows) == 2:
        long_r, short_r = rows[0], rows[1]
        better = "做多" if long_r["total_pnl"] >= short_r["total_pnl"] else "做空"
        print(f"\n这段行情里 {better} 更优："
              f"做多 {fmt_money(long_r['total_pnl'])}U vs 做空 {fmt_money(short_r['total_pnl'])}U")
        print(f"（{shape_desc}）")

        # 结论必须结合形态说，否则「跌了就做空赚」这种错误直觉会被强化
        if shape_key == "down":
            note = "单边下跌里做空一路顺势止盈、做多一路逆势加仓，差距是结构性的"
        elif shape_key == "up":
            note = "单边上涨里做多很快卖光踏空、做空持续逆势开空亏损，同样是结构性的"
        elif shape_key == "v":
            note = ("这段行情从极值折返了一大截：低谷附近开的仓会在回撤段全部变成浮亏，"
                    "别只看首尾涨跌幅")
        elif shape_key == "flat":
            note = "窄幅横盘里两个方向都赚不到钱，格宽相对波动太厚，一笔都打不穿"
        else:
            # 「两个方向接近」这句话不能无条件说。
            # 真实数据里 -43.75% 的行情因为折返段多，一度被标成震荡，
            # 于是结论写「两个方向收益接近」，而表里差了 460U——结论和数字打架，
            # 比没有结论更糟。所以这里按实际差额判断要不要说这句话。
            gap = abs(long_r["total_pnl"] - short_r["total_pnl"])
            base = max(abs(long_r["total_pnl"]), abs(short_r["total_pnl"]), 1e-9)
            if gap / base > 0.3:
                note = ("标成震荡但两个方向差了 3 成以上：说明行情在震荡之外还有隐含方向，"
                        "不要当纯震荡看待")
            else:
                note = "宽幅震荡里两个方向收益接近，说明网格赚的是震荡而不是方向"
        print(f"（{note}）")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
