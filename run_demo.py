# -*- coding: utf-8 -*-
"""
run_demo.py — 离线回放三种典型行情，直观对比单向 / 双向网格的表现
================================================================================

不需要 API KEY，不联网，纯用合成价格序列驱动策略的 step() 方法。

三个场景：
    A. 震荡市    —— 价格在 150 上下 ±10% 来回摆动（网格的理想环境）
    B. 单边下跌  —— 从 150 一路跌到 80（网格的地狱环境）
    C. 单边上涨  —— 从 150 一路涨到 260（网格的「踏空」环境）

跑完会打印一张对比表，你可以直接看到：
    - 震荡市里，双向 > 单向（双向两边都在赚）
    - 单边下跌里，单向套牢（甚至触发止损），双向靠空头挽回一部分
    - 单边上涨里，单向早早卖光踏空，双向的空头持续亏损

这就是 README 里「适用场景 / 弊端」那一节的量化证据。
"""

from __future__ import annotations

import logging
import math
import random
from typing import List, Tuple

from common import GridConfig
from grid_dual import DualGridBot
from grid_single import SingleGridBot


# =============================================================================
# 一、三个行情生成器
# =============================================================================


def gen_oscillating(n: int = 1380, center: float = 150.0) -> List[float]:
    """震荡市：正弦主波 + 小幅随机噪声。

    ±9% 的振幅刚好覆盖 ±7 档（格宽 1.2% 时），能让大部分档位反复穿越。
    噪声用来模拟真实盘口的抖动，避免价格「完美」地卡在档位线上。

    为什么步数取 1380 而不是整数 1500：
        sin 的周期是 2*pi*55 ≈ 345 步，1380 = 345 * 4，正好 4 个完整周期。
        这样回放结束时价格会回到中枢附近，否则结尾恰好落在波峰/波谷时，
        「浮动盈亏」这一项会严重失真，两类策略的对比就变成比谁的运气好。
        做策略回放时，务必让样本的起止点处于同一相位，这是最容易被忽略的坑。
    """
    rng = random.Random(42)          # 固定种子，保证每次跑结果一致、可复现
    out: List[float] = []
    for i in range(n):
        wave = 0.09 * math.sin(i / 55.0)          # 主趋势：周期约 345 步
        noise = rng.gauss(0, 0.0025)              # 高频噪声
        out.append(center * (1 + wave + noise))
    return out


def gen_downtrend(n: int = 1500, start: float = 150.0) -> List[float]:
    """单边下跌：每步 -0.035%，1500 步后约 0.99965^1500 = 0.59，即跌到 88 附近。

    选 -35% 左右的总跌幅是有意为之：这个幅度足以让单向网格买满所有档位并
    触发价格止损，又不至于跌到「当然会亏」的极端值，能真实反映网格的痛点。
    """
    return [start * (0.99965 ** i) for i in range(n)]


def gen_uptrend(n: int = 1500, start: float = 150.0) -> List[float]:
    """单边上涨：每步 +0.036%，1500 步后约 1.00036^1500 = 1.72，即涨到 257 附近。"""
    return [start * (1.00036 ** i) for i in range(n)]


# =============================================================================
# 二、回放 + 统计
# =============================================================================


def run_scenario(bot_cls, prices: List[float], grid_pct: float) -> dict:
    """构造一个 bot，把价格序列逐个喂进去，返回统计结果。

    注意这里用的是 bot.step(price) 而不是 bot.run()：
    实盘的 run() 内部是「拉行情 -> step -> sleep」的无限循环，
    而回放只需要其中的 step，所以直接喂价格即可。这也是把 step
    单独抽出来的最大好处——同一份交易逻辑，实盘和回测跑的是同一段代码，
    不存在「回测一套、实盘另一套」的经典坑。
    """
    cfg = GridConfig(
        base_price=prices[0],     # 以序列起点作为基准价，模拟「开机即建网格」
        grid_pct=grid_pct,
        grid_count_down=10,
        grid_count_up=10,
        order_notional=50.0,
        max_open_levels=12,
        leverage=3,
        stop_loss_pct=0.15,
        dry_run=True,
        offline=True,             # 关键：不创建 ccxt 实例，全程离线
        state_file=None,          # 不落盘，避免污染真实状态文件
        poll_interval=0,
        log_dir="",               # 演示脚本不写日志文件，结果只看上面打印的表格
        # 关掉开仓闸门：本节要比的是「单向 vs 双向」的结构差异，
        # 闸门只作用于单向，开着会让对比混入第三个变量。
        # 闸门单独的效果验证在 run_monitor_demo.py。
        monitor_enabled=False,
        monitor_thread=False,
    )

    bot = bot_cls(cfg)
    # 把日志压到 ERROR，否则上千步的成交/告警日志会刷屏。想看细节就改成 INFO
    bot.log.setLevel(logging.ERROR)

    for price in prices:
        bot.step(price)

    last = prices[-1]

    # ---------- 统一汇总：把单向和双向的状态结构差异在这里抹平 ----------
    if isinstance(bot, SingleGridBot):
        realized = bot.state["realized_pnl"]
        long_unreal = sum((last - p["entry"]) * p["qty"]
                          for p in bot.state["positions"].values())
        short_unreal = 0.0
        open_levels = len(bot.state["positions"])
        net = open_levels
    else:
        realized = bot.state["long_realized"] + bot.state["short_realized"]
        long_unreal = sum((last - p["entry"]) * p["qty"]
                          for p in bot.state["long_pos"].values())
        short_unreal = sum((p["entry"] - last) * p["qty"]
                           for p in bot.state["short_pos"].values())
        open_levels = len(bot.state["long_pos"]) + len(bot.state["short_pos"])
        net = len(bot.state["long_pos"]) - len(bot.state["short_pos"])

    return {
        "realized": realized,
        "unreal": long_unreal + short_unreal,
        "total": realized + long_unreal + short_unreal,
        "fees": bot.state["fees"],
        "trades": bot.state["trades"],
        "open_levels": open_levels,
        "net": net,
        "stopped": bot.state["stopped"],
    }


def print_table(title: str, rows: List[Tuple[str, dict]]) -> None:
    """打印一组对比结果。

    列的物理含义（看表前先明确，否则容易误读）：
        已实现   —— 已经平仓落袋的净盈亏，扣过两次手续费
        浮动盈亏 —— 还持有仓位的账面盈亏，价格一变就变
        合计     —— 前两者相加，这才是「现在全平能拿到多少」
        手续费   —— 累计成本，用来判断格宽是否设得太窄
        持仓档   —— 当前还开着多少个档位（多空合计）
        净敞口   —— 多头档数 - 空头档数；带正负号，+ 表示偏多，- 表示偏空
        状态     —— 停机表示已触发止损并平光，运行表示还在正常工作

    重点看「合计」和「净敞口」两列：合计是最终结果，净敞口告诉你
    这个结果有多依赖当前这个瞬间的价格——净敞口越大，价格稍一波动，
    合计就会剧烈变化（浮盈浮亏的杠杆效应）。
    """
    print(f"\n{'=' * 92}")
    print(f"  {title}")
    print(f"{'=' * 92}")
    print(f"{'策略':<12}{'已实现':>12}{'浮动盈亏':>12}{'合计':>12}"
          f"{'手续费':>10}{'成交笔数':>10}{'持仓档':>8}{'净敞口':>8}{'状态':>8}")
    print("-" * 92)
    for name, r in rows:
        print(f"{name:<12}{r['realized']:>+12.2f}{r['unreal']:>+12.2f}{r['total']:>+12.2f}"
              f"{r['fees']:>10.2f}{r['trades']:>10d}{r['open_levels']:>8d}"
              f"{r['net']:>+8d}{'停机' if r['stopped'] else '运行':>8}")
    print("-" * 92)


# =============================================================================
# 三、主流程
# =============================================================================


def main() -> None:
    # 统一用 1.2% 格宽，方便横向对比。
    # 只改格宽不改其他参数，才能看出「格宽」这一个变量的影响；
    # 如果两组同时改格宽和档数，结果变了根本不知道是哪个参数起的作用。
    pct = 0.012

    scenarios = [
        ("A. 震荡市（150 上下 ±9%）", gen_oscillating()),
        ("B. 单边下跌（150 → 约 88）", gen_downtrend()),
        ("C. 单边上涨（150 → 约 257）", gen_uptrend()),
    ]

    for title, prices in scenarios:
        print(f"\n\n### {title}   起点={prices[0]:.2f}  终点={prices[-1]:.2f}  "
              f"步数={len(prices)}")

        single = run_scenario(SingleGridBot, prices, pct)
        dual = run_scenario(DualGridBot, prices, pct)

        print_table(title, [("单向网格", single), ("双向网格", dual)])

        # 一句人话总结，方便快速抓住重点
        better = "双向" if dual["total"] > single["total"] else "单向"
        print(f"  >>> 本场景 {better}网格占优，差距 {abs(dual['total'] - single['total']):.2f} USDT")

    print("\n" + "=" * 92)
    print("提示：以上结果是「单格 50U、最多 12 档」的固定参数下的相对表现，")
    print("      换格宽/档数/止损线结论会变。建议自己改 pct 和格数多跑几组。")
    print("=" * 92)


if __name__ == "__main__":
    main()
