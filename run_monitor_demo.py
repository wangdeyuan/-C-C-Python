# -*- coding: utf-8 -*-
"""
run_monitor_demo.py — 验证「开仓闸门」到底值不值（做多 / 做空都跑）
================================================================================

对比两种配置在四种行情下的表现：
    A 组：闸门关闭（纯网格，只靠 max_open_levels 硬上限）
    B 组：闸门开启（开仓 30 格后，去化率低于 66% 就暂缓开仓）

四个场景：
    1. 震荡     150 上下 ±8%，20 个完整周期   —— 闸门的误伤测试
    2. 单边下跌 150 -> 125（-17%，约 43 格）   —— 闸门应该少亏
    3. 极端下跌 150 -> 115（-23%，约 65 格）   —— 闸门价值最大的地方
    4. V 型反转 150 -> 125 -> 150             —— 闸门会吃亏的地方

第 4 个场景是故意加的。任何风控都是有代价的，
只展示「下跌时少亏」而不展示「反弹时少赚」，就是在骗自己。

为什么做多和做空都要跑：
    闸门看的是「开仓/平仓」计数，两个方向共用一套逻辑。
    但「有用」这件事不能靠推理——做空在下跌行情里本来就一路止盈，
    去化率高得很，闸门可能压根不介入；只有在上涨行情里它才会起作用。
    所以两个方向必须各自验证，不能想当然。

用法：
    python run_monitor_demo.py                # 做多和做空都跑
    python run_monitor_demo.py --direction short
"""

from __future__ import annotations

import argparse
import logging
import math
from dataclasses import replace
from typing import List, Optional, Tuple

from common import GridConfig, position_unrealized
from grid_single import SingleGridBot


# =============================================================================
# 一、价格序列
# =============================================================================


def gen_osc(n: int = 1601, center: float = 150.0, amp: float = 0.08,
            period: int = 80) -> List[float]:
    """震荡：正弦波，n 取周期整数倍，保证首尾同相位。

    period=80 步一个周期，1601 步正好 20 个周期，终点回到中枢 150。
    首尾同相位很重要：否则结尾停在波峰/波谷，「浮动盈亏」会严重失真。
    """
    return [center * (1 + amp * math.sin(2 * math.pi * i / period)) for i in range(n)]


def gen_down(n: int, start: float, end: float) -> List[float]:
    """单边趋势：等比递进，从 start 平滑走到 end。"""
    ratio = (end / start) ** (1.0 / max(1, n - 1))
    return [start * (ratio ** i) for i in range(n)]


def gen_v(n: int = 1200, start: float = 150.0, bottom: float = 125.0) -> List[float]:
    """V 型：先跌到底部，再原路涨回起点。"""
    half = n // 2
    return gen_down(half, start, bottom) + gen_down(half, bottom, start)


# =============================================================================
# 二、跑一个场景
# =============================================================================


def base_cfg(direction: str = "long") -> GridConfig:
    """100 格网格的基准配置。

    为什么 max_open_levels 设 60 而不是 30：
        闸门的监管线是「开仓 30 格」，如果硬上限也设 30，
        闸门永远没机会先于硬上限生效，这个对比就失去意义了。
        正确的关系是：闸门是「早期预警」，硬上限是「最后兜底」。
    """
    return GridConfig(
        base_price=150.0,
        grid_pct=0.004,        # 0.4% 一格，100 格覆盖 122.7 ~ 183.4
        grid_count_down=50,
        grid_count_up=50,
        order_notional=20.0,   # 单格 20U，满 60 档 = 1200U
        max_open_levels=60,
        leverage=3,
        stop_loss_pct=0.15,
        dry_run=True,
        offline=True,
        state_file=None,
        poll_interval=0,
        direction=direction,
        monitor_thread=False,  # 回测不需要打印线程
        log_dir="",            # 演示脚本不落日志文件，只在控制台看结果
        log_level="ERROR",
        monitor_buy_trigger=30,
        monitor_min_sell_ratio=0.66,
        monitor_resume_ratio=0.75,
    )


def run(prices: List[float], gate_on: bool, direction: str = "long") -> dict:
    """跑一遍，返回统计。

    关键做法：用 dataclasses.replace 复制一份配置，而不是改原对象。
        因为 GridConfig 是 dataclass，直接改字段会污染基准配置，
        导致先跑的「闸门关」把参数带进后面的「闸门开」，两组结果全军覆没。
        replace 返回新实例，天然隔离。

    另外 offline=True + state_file=None 也是必须的：
        前者避免去连交易所，后者避免把回测状态写进真实的状态文件，
        否则你下次实盘启动会读到回测残留的持仓，直接对不上账。
    """
    cfg = replace(base_cfg(direction), monitor_enabled=gate_on)
    bot = SingleGridBot(cfg)
    bot.log.setLevel(logging.ERROR)   # 回测静音

    for p in prices:
        bot.step(p)

    last = prices[-1]
    st = bot.state
    unreal = position_unrealized(st["positions"], last, cfg.is_long)

    # 返回的字段刻意和 backtest.py 保持同一套命名（total/peak/exposure），
    # 这样两个脚本的结果可以互相引用，不用做口径换算
    return {
        "resumes": bot.gate.resume_count,   # 闸门「解除暂停」的次数，用来衡量抖动
        "realized": st["realized_pnl"],
        "unreal": unreal,
        "total": st["realized_pnl"] + unreal,
        "trades": st["trades"],
        "peak": st["peak_levels"],
        "exposure": st["peak_levels"] * cfg.order_notional,
        "opens": st["open_count"],
        "closes": st["close_count"],
        "stopped": st["stopped"],
    }


# =============================================================================
# 三、打印
# =============================================================================


def show(title: str, prices: List[float], direction: str) -> None:
    """跑同一段行情两次（闸门关 / 闸门开），并排打印对比。

    为什么要「同一段行情跑两次」而不是两次不同行情对比：
        只有价格序列完全相同，差异才能 100% 归因于闸门本身。
        这是做参数对比实验的基本纪律——一次只改一个变量。
    """
    # 两次都用同一份 prices（同一个列表对象），这不会出问题：
    #   bot.step() 只读不写价格序列，不会把序列改掉。
    # 含义上这两次运行除 monitor_enabled 外完全一致，差异只能来自闸门。
    off = run(prices, gate_on=False, direction=direction)
    on = run(prices, gate_on=True, direction=direction)

    d_label = "做多" if direction == "long" else "做空"
    o, c = ("买", "卖") if direction == "long" else ("开空", "平空")

    print(f"\n{title}   [{d_label}]")
    print(f"  价格 {prices[0]:.2f} -> {min(prices):.2f} -> {prices[-1]:.2f}   共 {len(prices)} 步")
    # 列说明：
    #   峰值档数 —— 整段行情中同时持仓的最大档数，直接对应「最坏情况要压多少钱」
    #   峰值敞口 —— 峰值档数 * 单格 20U，这才是真正的风险金额
    #   开合     —— 闸门从暂停恢复的次数，数字很大说明滞回带设窄了，在疯狂抖动
    print(f"  {'':<10}{'合计盈亏':>12}{'已实现':>10}{'浮动':>10}"
          f"{'峰值档数':>10}{'峰值敞口':>12}{f'{o}/{c}':>13}{'开合':>6}")
    print("  " + "-" * 86)
    for name, r in (("闸门关", off), ("闸门开", on)):
        print(f"  {name:<10}{r['total']:>+12.2f}{r['realized']:>+10.2f}{r['unreal']:>+10.2f}"
              f"{r['peak']:>10d}{r['exposure']:>11.0f}U"
              f"{r['opens']:>6d}/{r['closes']:<6d}{r['resumes']:>5d}")

    d_total = on["total"] - off["total"]
    d_peak = off["peak"] - on["peak"]
    # 两组都没成交时不能说「闸门更差」：那是「这个场景根本没触发交易」，
    # 跟闸门无关（比如做空遇到一路下跌的行情，一次上穿都没有）。
    if off["trades"] == 0 and on["trades"] == 0:
        print("  " + "-" * 86)
        print("  本场景闸门关 / 开两组都没有成交（行情单向走完，从未触发开仓条件），无可比性")
        return
    verdict = "闸门更优" if d_total > 0 else "闸门更差"
    # 基数太小的时候不显示百分比：分母只有 3U 时，1U 的差异会显示成 -35%，
    # 看着很吓人但没有任何实际意义，这种数字只会误导判断。
    if abs(off["total"]) >= 10:
        pct_txt = f"{d_total / abs(off['total']) * 100:+.1f}%，"
    else:
        pct_txt = ""
    print("  " + "-" * 86)
    print(f"  差异：盈亏 {d_total:+.2f} U（{pct_txt}{verdict}）   "
          f"峰值敞口减少 {d_peak} 档 / {d_peak * 20:.0f}U   "
          f"闸门开合 {on['resumes']} 次")


def main(argv: Optional[List[str]] = None) -> None:
    """四个场景的选取逻辑。

    1 震荡：闸门的「误伤测试」。震荡里开平本来平衡，闸门如果在这里大量介入，
            说明参数太紧，实盘会白白少赚。
    2 单边跌：做多的「主场景」。跌 17% 时它应该开始体现出价值。
    3 极端跌：做多的「极限场景」。跌 23% 时敞口差距最大，这是它存在的意义。
    4 V 型反转：闸门的「反向成本」。低位停手 -> 反弹时货少 -> 少赚，
            这一条最容易被忽略，但它是真金白银的代价。
    """
    # 只暴露一个参数就够：方向。场景固定四个，是为了让输出可以逐行对比；
    # 场景可配置的话，每次跑出来的表结构都不一样，反而没法比较
    ap = argparse.ArgumentParser(description="开仓闸门效果验证")
    ap.add_argument("--direction", choices=("long", "short", "both"), default="both")
    args = ap.parse_args(argv)

    directions = ["long", "short"] if args.direction == "both" else [args.direction]

    print("=" * 86)
    print("  开仓闸门效果验证：开仓 30 格后，去化率 < 66% 暂缓开仓（恢复线 75%）")
    print("  100 格网格 / 格宽 0.4% / 单格 20U / 硬上限 60 档 / 止损 15%")
    print("=" * 86)

    scenarios: List[Tuple[str, List[float]]] = [
        ("1. 震荡（150 ±8%，20 个完整周期）", gen_osc()),
        ("2. 单边下跌（150 -> 125，-17%）", gen_down(900, 150.0, 125.0)),
        ("3. 极端下跌（150 -> 115，-23%）", gen_down(900, 150.0, 115.0)),
        ("4. V 型反转（150 -> 125 -> 150）", gen_v()),
    ]

    # 外层循环方向、内层循环场景：
    #   这样同一个方向的四个场景连续打印，方便横向比较「同一个方向在不同行情下的表现」。
    #   如果反过来（外层场景、内层方向），你会看到大量交叉对比，读起来很累。
    for direction in directions:
        for title, prices in scenarios:
            show(title, prices, direction)

    # 读法说明必须跟着输出一起给，否则单独的表格很容易被误读成「闸门有用/没用」
    print("\n" + "=" * 86)
    print("  读法：")
    print("    - 场景 2 / 3：闸门把峰值敞口压小了，亏损也随之减少，这就是它的价值")
    print("    - 场景 4：闸门在低位停止开仓，反弹时手里货少，反而少赚——这是它的代价")
    print("    - 场景 1：震荡市里开平本来就很平衡，闸门几乎不介入，接近无损")
    print("    - 做空那一组的「场景 2/3」是顺风行情，闸门大概率不介入（去化率本来就高），")
    print("      要验证做空的闸门价值，应该看上涨行情——用 backtest.py 跑 uptrend 即可")
    print("=" * 86)


if __name__ == "__main__":
    main()
