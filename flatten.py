#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
flatten.py — 强制平掉状态文件里的全部持仓（机器人已经不在跑时用）

为什么需要它：
    控制台上的「一键平仓」优先给运行中的机器人发 SIGUSR1，由交易进程自己平仓，
    这样账目、交易所、状态文件三者天然一致。
    但如果机器人已经崩了 / 被 kill -9 / systemd 重启前留下残仓，
    信号就没地方发——持仓还挂在交易所上，页面显示「未运行」，
    这时候需要有人直接按状态文件去平。本脚本就是那个「有人」。

**绝不能和运行中的机器人同时跑**：
    两个进程会同时写同一份状态文件、同时下平仓单，
    轻则重复平仓（变成反向开仓），重则账目彻底对不上。
    控制台按「有进程 -> 发信号，无进程 -> 调本脚本」分派，就是为了避开这件事。

用法：
    python flatten.py --state-file state/dash_long.json --symbol SOL/USDT:USDT \
        --direction long --live            # 实盘平仓（默认模拟盘，只改本地账本）

输出：
    stdout 最后一行是 JSON（控制台解析它）：{"ok": true, "closed": 3, "pnl": 1.23, ...}
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, Optional

from common import GridConfig, fetch_last_price
from grid_single import SingleGridBot


def parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="按状态文件强制平掉全部持仓（机器人未运行时使用）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--state-file", required=True, help="状态文件路径（持仓来源）")
    p.add_argument("--symbol", default="SOL/USDT:USDT",
                   help="ccxt 符号；不带冒号=现货，带冒号=U 本位合约")
    p.add_argument("--direction", choices=("long", "short"), default="long")
    p.add_argument("--exchange", default="binance", help="ccxt 交易所 id")
    p.add_argument("--sandbox", action="store_true", help="走测试网")
    p.add_argument("--live", action="store_true",
                   help="真实下单（默认模拟盘：只清本地账本，不碰交易所）")
    p.add_argument("--proxy", default=None, help="HTTP(S) 代理")
    p.add_argument("--hedge-mode", action="store_true", help="双向持仓模式")
    p.add_argument("--log-dir", default="logs", help="日志目录")
    return p.parse_args(argv)


def build_config(args: argparse.Namespace, price: float) -> GridConfig:
    """只带上「连交易所 / 记账」必需的字段。

    网格几何参数（格宽、档数）在这里没有意义：平仓不需要网格，
    传默认值即可。但要保证 GridConfig 的校验能过，所以 max_open_levels
    保持默认（20）——它必须大于闸门监管线（10）。
    """
    return GridConfig(
        symbol=args.symbol,
        direction=args.direction,
        dry_run=not args.live,
        sandbox=args.sandbox,
        base_price=price,
        state_file=args.state_file,
        exchange=args.exchange,
        hedge_mode=args.hedge_mode,
        proxy=args.proxy or "",
        log_dir=args.log_dir,
        log_level="INFO",
        log_console=False,      # 只写文件，避免日志混进 stdout 的 JSON
    )


def main(argv: Optional[list] = None) -> int:
    args = parse_args(argv)

    # 取价失败就没法平仓：市价单也需要一个「参考价」来记账，
    # 硬编一个价格会让盈亏算错，宁可失败让用户看见。
    probe = build_config(args, price=1.0)
    try:
        price = fetch_last_price(probe)
    except SystemExit:
        raise
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"取价失败: {exc}"}, ensure_ascii=False))
        return 2

    cfg = build_config(args, price=price)
    bot = SingleGridBot(cfg)          # 构造时自动从 state 文件恢复持仓

    positions: Dict[str, Any] = bot.state.get("positions") or {}
    before = len(positions)
    if before == 0:
        print(json.dumps({"ok": True, "closed": 0, "price": price,
                          "msg": "状态文件里没有持仓，无需平仓"}, ensure_ascii=False))
        return 0

    realized_before = float(bot.state.get("realized_pnl") or 0.0)
    bot.prev_price = price
    try:
        bot._close_all(price, "手动平仓（离线兜底）")
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"平仓失败: {exc}", "price": price},
                         ensure_ascii=False))
        return 3

    bot.state["tp_done"] = []
    bot.store.save(bot.state)

    after = len(bot.state.get("positions") or {})
    pnl = float(bot.state.get("realized_pnl") or 0.0) - realized_before

    # 只把结果打到 stdout 的最后一行，日志早就被 log_console=False 挡在文件里了
    print(json.dumps({
        "ok": True,
        "closed": before - after,
        "remaining": after,
        "price": round(price, 8),
        "pnl": round(pnl, 8),
        "realized_total": round(float(bot.state.get("realized_pnl") or 0.0), 8),
        "live": bool(args.live),
    }, ensure_ascii=False))
    return 0 if after == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
