#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""格宽 vs 手续费：每笔平仓到底赚不赚钱。

要回答的问题只有一个：
    「格宽设多少，才能让每一笔平仓在扣完手续费之后是正的？」

这件事在下单之前就能算清楚，和行情无关：
    单笔净收益 = (平仓幅度 - 2 x 单边费率) x 名义金额
反弹一格平仓时「平仓幅度」就是格宽；触发生段止盈时是止盈阈值。
所以两个门槛是同一个公式，很多人只调格宽、忘了止盈阈值也得过门槛。

本脚本做两件事：
    1) 解析解：给定费率，算出盈亏平衡格宽（无滑点）与含滑点的建议值
    2) 实证：用真实 K 线跑不同格宽，看 avg_pnl_per_close 是否与公式吻合，
       以及「每笔都赚」要付出多少成交次数的代价

用法：
    python research/grid_width_fee.py
"""

import argparse
import os
import sys
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backtest import expand_hl, load_csv_prices, make_config, run_backtest  # noqa: E402


def make_ns(grid_pct: float, **kw) -> argparse.Namespace:
    """构造 make_config 需要的参数。用 Namespace 而不是 GridConfig(...)，
    是为了继承 make_config 里那些「回测专用」的正确默认值（offline、不落盘等）。"""
    ns = argparse.Namespace(
        symbol=kw.get("symbol", "SOL/USDT:USDT"),
        tp_ladder="",            # 不启用分段止盈，只测「反弹一格平」
        tp_mode="avg",
        tp_level_pct=0.015,
        tp_step_pct=0.02,
        tp_step_levels=2,
        base_price=kw.get("base_price", 0.0),
        grid_pct=grid_pct,
        down=kw.get("down", 40),
        up=kw.get("up", 40),
        notional=kw.get("notional", 20.0),
        max_levels=kw.get("max_levels", 40),
        stop_loss=kw.get("stop_loss", 0.99),   # 关掉止损，避免它污染平仓样本
        take_profit=0.0,
        log_dir="logs",
        log_file="",
        log=False,
        verbose=False,
        no_gate=True,            # 关闸门：只测格宽本身的影响
        gate_trigger=30,
        gate_ratio=0.66,
        gate_resume=0.9,
    )
    return ns


def run_one(prices: List[float], grid_pct: float, fee: float, **kw) -> Dict[str, Any]:
    cfg = make_config(make_ns(grid_pct, **kw), "long")
    # make_config 不暴露费率，这里直接覆盖：0.0005 是 taker 5bp
    cfg.fee_rate = fee
    metrics, _ = run_backtest(prices, cfg)
    closes = metrics["closes"] or 0
    avg = metrics["avg_pnl_per_close"]
    return {
        "grid_pct": grid_pct,
        "fee": fee,
        "trades": metrics["trades"],
        "opens": metrics["opens"],
        "closes": closes,
        "realized": metrics["realized"],
        "unrealized": metrics["unrealized"],
        "total": metrics["total_pnl"],
        "fees": metrics["fees"],
        "avg_per_close": avg,
        "avg_per_close_pct": (avg / 20.0 * 100) if closes else 0.0,
        "theory_pct": (grid_pct - 2 * fee) * 100,
        "win_rate": metrics["win_rate"],
        "peak_levels": metrics["peak_levels"],
        # 修正口径：假设成交价严格等于档位价（限价单挂单），
        # 每笔平仓幅度就是 1 个格宽。回测引擎在跳空时让同一 tick 的
        # 多个档位都以 cur 成交，会产生「一次买 3 格、反弹 1 格全平」
        # 的假利润，实测列因此系统性偏高，只有这一列能拿来判断门槛。
        "fix_net": closes * (grid_pct - 2 * fee) * kw.get("notional", 20.0),
    }


def analyze_balance(fee: float, slip: float = 0.0):
    """解析解：盈亏平衡格宽。"""
    return 2 * fee + 2 * slip


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="data/sol_1m.csv")
    ap.add_argument("--notional", type=float, default=20.0)
    ap.add_argument("--max-levels", type=int, default=40)
    args = ap.parse_args()

    prices, _desc = load_csv_prices(args.csv)
    p0, p1 = prices[0], prices[-1]
    print(f"\n数据：{args.csv}  {len(prices)} 根  价格 {p0:.2f} → {p1:.2f} "
          f"({(p1 / p0 - 1) * 100:+.2f}%)")

    fee = 0.0005
    print("\n" + "=" * 100)
    print(f"一、解析解（单边费率 {fee * 100:.3f}%，每格 {args.notional:g}U）")
    print("=" * 100)
    breakeven = analyze_balance(fee)
    bps = analyze_balance(fee, slip=0.0001)
    bps2 = analyze_balance(fee, slip=0.0002)
    print(f"  纯手续费盈亏平衡格宽 = 2 × {fee * 100:.3f}% = {breakeven * 100:.3f}%"
          f"  → 每格 {breakeven * args.notional:.4f}U 毛利刚好被费用吃干净")
    print(f"  含 1bp 滑点          = {bps * 100:.3f}%   → 每格净赚 "
          f"{(bps - breakeven) * args.notional:+.4f}U 起点")
    print(f"  含 2bp 滑点          = {bps2 * 100:.3f}%  → 每格净赚 "
          f"{(bps2 - breakeven) * args.notional:+.4f}U 起点")
    print(f"\n  本次实跑用的 0.050% 格宽：每格毛利 {0.0005 * args.notional:.4f}U，"
          f"往返费用 {2 * fee * args.notional:.4f}U → 净 {-0.0005 * args.notional:+.4f}U/格（结构性亏损）")

    print("\n" + "=" * 100)
    print("二、实证扫描（真实 K 线，无分段止盈，反弹一格平）")
    print("=" * 100)
    widths = [0.0005, 0.0008, 0.001, 0.0012, 0.0015, 0.002, 0.003, 0.005, 0.008, 0.012]
    rows = [run_one(prices, w, fee, notional=args.notional,
                    max_levels=args.max_levels, down=args.max_levels,
                    up=args.max_levels, base_price=p0) for w in widths]

    head = (f"{'格宽':>7}{'成交':>6}{'平仓':>6}{'修正净':>10}{'期末浮亏':>11}"
            f"{'修正总':>10}{'每笔%':>9}{'峰值档':>7}")
    print(head)
    print("-" * 100)
    for r in rows:
        fix_total = r["fix_net"] + r["unrealized"]
        print(f"{r['grid_pct'] * 100:>6.2f}%{r['trades']:>6d}{r['closes']:>6d}"
              f"{r['fix_net']:>+10.2f}{r['unrealized']:>+11.2f}"
              f"{fix_total:>+10.2f}{r['avg_per_close_pct']:>+8.3f}%"
              f"{r['peak_levels']:>7d}")
    print("\n列说明：")
    print("  修正净   已平仓部分的真实利润 = 平仓数 ×（格宽 - 往返费率）× 20U（成交价按档位价算）")
    print("  期末浮亏  没平掉的持仓按最后价估的盈亏。它跟格宽无关，跟「接了多少货」有关")
    print("  修正总   修正净 + 期末浮亏 = 这段行情下你实际能拿到的钱")
    print("  每笔%    回测实测的单笔幅度，含跳空价差，只作参考、不能用它判断门槛")

    print("\n" + "=" * 100)
    print("三、费率敏感性：要多少格宽才能打平")
    print("=" * 100)
    print(f"{'费率档位':<26}{'单边':>8}{'往返':>8}{'打平格宽':>10}{'建议格宽':>10}")
    print("-" * 100)
    tiers = [
        ("maker 挂单（返佣/VIP）", 0.0002),
        ("taker 普通（本次实跑）", 0.0005),
        ("taker 无折扣/小所", 0.0010),
        ("taker 高费率", 0.0020),
    ]
    for name, f in tiers:
        be = analyze_balance(f)
        suggest = analyze_balance(f, slip=0.0002)
        print(f"{name:<26}{f * 100:>7.3f}%{f * 2 * 100:>7.3f}%"
              f"{be * 100:>9.3f}%{suggest * 100:>9.3f}%")

    print("\n注：建议格宽 = 往返费率 + 2bp×2 滑点缓冲（现货薄、合约略厚）。")
    print("    逐档止盈阈值同样受这个门槛约束：阈值 < 往返费率时，止盈单本身就是亏的。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
