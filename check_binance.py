#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_binance.py — 接币安之前的「连接体检」（只读，绝不下单）。

为什么单独写一个检查脚本，而不是直接 `grid_single.py --live`：
    实盘一启动就会真的下单。而「连不上 / 密钥没权限 / 最小名义额不够 /
    时间戳偏移 / 持仓模式没对上」这些问题，在网格日志里的表现全都是
    「一直没成交」或者「下单被拒」，你要在一堆价格日志里翻几十行才看得到。
    这几十秒的体检能把这些坑全部提前问出来，且不会产生任何委托。

它检查什么（按顺序，失败即停）：
    1) 网络：能不能连上目标端点（主网 fapi.binance.com / 测试网 testnet.binancefuture.com）
    2) 时钟：本机与交易所的时间偏移（超过 1 秒就可能报 -1021 Timestamp outside recvWindow）
    3) 合约规格：最小下单量、最小名义额、价格/数量精度（决定你的 --notional 够不够）
    4) 账户（需要密钥）：USDT 余额、持仓模式（单向/双向）、当前杠杆、已有持仓
    5) 收尾建议：把上面几项翻译成「你接下来该怎么跑」

用法：
    # 测试网（不需要密钥也能做前 3 项）
    python check_binance.py --sandbox

    # 测试网 + 密钥（把 4 也查了）
    export BINANCE_KEY=...   BINANCE_SECRET=...
    python check_binance.py --sandbox

    # 主网（国内需要代理）
    python check_binance.py --proxy http://127.0.0.1:7890
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any, Dict, Optional, Tuple

from common import GridConfig, build_ccxt_client

OK = "  [OK]  "
WARN = "  [注意]"
FAIL = "  [失败]"


def parse_args() -> argparse.Namespace:
    """只接受连接相关参数，故意不提供 --live —— 这个脚本永远不下单。"""
    p = argparse.ArgumentParser(
        description="币安连接体检（只读，不下单）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--symbol", default="SOL/USDT:USDT",
                   help="ccxt 交易对；带冒号=U 本位合约，不带=现货")
    p.add_argument("--sandbox", action="store_true",
                   help="检查币安合约测试网 testnet.binancefuture.com")
    p.add_argument("--proxy", default=None,
                   help="HTTP(S) 代理，默认读 HTTPS_PROXY / HTTP_PROXY")
    p.add_argument("--notional", type=float, default=20.0,
                   help="你打算每格投多少 U，用来校验是否达到交易所最小名义额")
    return p.parse_args()


def make_config(args: argparse.Namespace) -> GridConfig:
    """复用主程序的配置类，保证检查和实盘用的是同一套连接参数。

    这里 dry_run 恒为 True：不是「假装下单」，而是「连凭证都不注入」，
    从代码层面保证 check 脚本不可能发出委托。
    """
    proxy = (args.proxy or os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
             or os.getenv("HTTP_PROXY") or os.getenv("http_proxy") or "")
    return GridConfig(
        symbol=args.symbol,
        exchange="binance",
        sandbox=args.sandbox,
        proxy=proxy,
        dry_run=True,          # 固定：不注入密钥、不下单
        base_price=1.0,        # 占位，避免 0 价参与任何档位计算
        log_dir="",            # 体检不落盘日志
        log_console=True,
        monitor_enabled=False,
        monitor_thread=False,
    )


def has_credentials() -> bool:
    """主网/测试网的密钥都从环境变量读，命名与 grid_single.py 保持一致。"""
    key = os.getenv("EXCHANGE_KEY") or os.getenv("BINANCE_KEY")
    secret = os.getenv("EXCHANGE_SECRET") or os.getenv("BINANCE_SECRET")
    return bool(key and secret)


def check_network(ex: Any, symbol: str) -> Tuple[bool, str]:
    """第 1 关：能不能拉到行情。

    这是最基础的一关。国内直连主网通常卡在这里（超时/连接重置），
    而测试网一般可以直连——所以「主网连不上」不等于「代码坏了」。

    为什么不直接打 /ping：
        ping 只说明 HTTP 到得了，不说明 markets 加载成功、也不说明这个
        交易对存在。网格启动时第一件事是 fetch_ticker + load_markets，
        体检就应该复现这一步，而不是用更弱的检查给出虚假的绿色。
    """
    try:
        ticker = ex.fetch_ticker(symbol)
        last = float(ticker.get("last") or 0)
        if last <= 0:
            # 有些交易对在测试网存在但没有成交，last 会是 None 或 0。
            # 这不算网络问题，但同样跑不了网格，所以按失败处理。
            return False, f"ticker.last 非正数: {ticker}"
        return True, f"{symbol} 最新价 {last:.4f}"
    except Exception as exc:
        # 把异常类型一起打出来：RequestTimeout / NetworkError / BadSymbol
        # 三种原因对应的处理完全不同，只打 message 经常看不出是哪一种。
        return False, f"{type(exc).__name__}: {exc}"


def check_clock(ex: Any) -> Tuple[bool, str]:
    """第 2 关：本机时间与交易所时间的偏移。

    签名请求带 timestamp + recvWindow（默认 5000ms）。本机时间偏 1 秒以上，
    下单就会报 -1021，而且报错信息完全没提「你的表不准」，非常容易被误导。
    容器 / 老虚拟机 / 睡眠唤醒后的笔记本都很容易偏。

    为什么阈值取 1000ms 而不是 recvWindow 的 5000ms：
        recvWindow 是「交易所愿意接受的窗口」，不是「安全余量」。
        请求本身还有网络往返（国内走代理常见 200~400ms），
        留 4 秒余量在实际链路上并不算多，1 秒是既安全又不会误报的折中。
    """
    try:
        server_ms = float(ex.fetch_time())
        local_ms = time.time() * 1000.0
        drift = local_ms - server_ms
        ok = abs(drift) < 1000
        msg = f"偏差 {drift:+.0f} ms"
        if not ok:
            msg += "（超过 1000ms，请同步系统时间：sudo timedatectl set-ntp true）"
        return ok, msg
    except Exception as exc:
        # 拿不到时间不算致命：公开行情能拉，说明网络至少通了一半
        return False, f"无法获取服务器时间: {type(exc).__name__}: {exc}"


def check_market(ex: Any, symbol: str, notional: float) -> Tuple[bool, str]:
    """第 3 关：合约规格 vs 你的单格金额。

    网格最常见的「下单被拒」不是密钥问题，而是 --notional 20U 换算成
    SOL 数量后低于最小下单量，或者低于最小名义额（币安 U 本位是 5 USDT）。
    这一关把「你该把 --notional 调到多少」直接算出来。
    """
    try:
        ex.load_markets()
        m = ex.market(symbol)
    except Exception as exc:
        return False, f"加载合约信息失败: {type(exc).__name__}: {exc}"

    min_amount = (m.get("limits", {}).get("amount") or {}).get("min")
    min_cost = (m.get("limits", {}).get("cost") or {}).get("min")
    amount_step = (m.get("precision", {}) or {}).get("amount")
    price_step = (m.get("precision", {}) or {}).get("price")
    contract_size = m.get("contractSize") or 1.0

    # 三个字段的含义，写清楚省得反复查文档：
    #   limits.amount.min  单笔最小「数量」（SOL 个数，不是 U）
    #   limits.cost.min    单笔最小「名义额」（按价格折算成 USDT）
    #   两者是「与」关系，任何一个不满足都会被拒单，所以要分别校验
    lines = [
        f"{m.get('id')}  type={m.get('type')}  linear={m.get('linear')}  "
        f"contractSize={contract_size}",
        f"最小下单量={min_amount}  最小名义额={min_cost} USDT  "
        f"数量精度={amount_step}  价格精度={price_step}",
    ]

    ok = True
    if min_cost and notional < float(min_cost):
        ok = False
        lines.append(
            f"你的单格金额 {notional}U 低于最小名义额 {min_cost}U → "
            f"请把 --notional 调到 ≥ {min_cost}U"
        )
    if min_amount:
        # 按体检当时的行情价估算单格能买到的数量，看会不会被精度截断成 0
        try:
            px = float(ex.fetch_ticker(symbol)["last"])
            qty = notional / px
            if qty < float(min_amount):
                ok = False
                lines.append(
                    f"按现价 {px:.4f} 算，{notional}U 只能买 {qty:.4f} 个，"
                    f"低于最小下单量 {min_amount} → 请提高 --notional"
                )
        except Exception:
            pass
    return ok, " | ".join(lines)


def check_account(ex: Any, symbol: str) -> Tuple[bool, str]:
    """第 4 关（需要密钥）：余额 / 持仓模式 / 杠杆 / 已有持仓。

    持仓模式是最容易踩的坑：账户是「双向持仓(hedge)」时，每张单必须带
    positionSide，否则报 -4061 position side does not match；
    而代码里是否传 positionSide 由 --hedge-mode / cfg.hedge_mode 决定。
    这里直接读交易所的真实设置，避免靠猜。
    """
    if not has_credentials():
        return False, "未检测到 API 密钥，跳过账户检查（export BINANCE_KEY / BINANCE_SECRET）"

    # 体检用的客户端是 dry_run，没注入密钥，这里显式补上（只读接口）。
    # 为什么不干脆用 dry_run=False 建一个「实盘客户端」：
    #     ExchangeClient 在实盘分支里会顺手调用 set_leverage，
    #     那是写操作。体检脚本必须保证「零副作用」，所以只补凭证、不碰别的。
    ex.apiKey = os.getenv("EXCHANGE_KEY") or os.getenv("BINANCE_KEY", "")
    ex.secret = os.getenv("EXCHANGE_SECRET") or os.getenv("BINANCE_SECRET", "")

    lines = []
    ok = True

    # ---- 余额 ----
    try:
        bal = ex.fetch_balance()
        usdt = (bal.get("USDT") or {})
        free = float(usdt.get("free") or 0)
        total = float(usdt.get("total") or 0)
        lines.append(f"USDT 可用={free:.2f} 总额={total:.2f}")
    except Exception as exc:
        # 这里的报错信息对用户最关键，原样保留：-2015 通常是 IP 白名单/权限问题
        return False, f"读取余额失败: {type(exc).__name__}: {exc}"

    # ---- 持仓模式 ----
    # 用 fapiPrivateGetPositionSideDual 这个「原始端点」，而不是 ccxt 的统一方法：
    # 统一方法在不同 ccxt 版本里名字换过，原始端点的路径多年没变，更稳。
    try:
        dual = ex.fapiPrivateGetPositionSideDual()
        is_hedge = bool(dual.get("dualSidePosition"))
        lines.append("持仓模式=" + ("双向(hedge)" if is_hedge else "单向(one-way)"))
        if is_hedge:
            lines.append("→ 账户是双向持仓，启动网格时必须加 --hedge-mode")
    except Exception as exc:
        lines.append(f"持仓模式未知（{type(exc).__name__}），请到网页端确认")

    # ---- 杠杆 ----
    try:
        risk = ex.fapiPrivateGetPositionRisk({"symbol": ex.market(symbol)["id"]})
        if isinstance(risk, list) and risk:
            lines.append(f"当前杠杆={risk[0].get('leverage')}x")
    except Exception:
        pass

    # ---- 已有持仓（避免「带着旧仓跑网格」把账算乱）----
    try:
        positions = ex.fetch_positions([symbol])
        held = [p for p in positions if abs(float(p.get("contracts") or 0)) > 0]
        if held:
            desc = ", ".join(
                f"{p.get('side')} {p.get('contracts')} @ {p.get('entryPrice')}" for p in held
            )
            lines.append(f"已有持仓: {desc}（建议先手动平掉再启动网格）")
        else:
            lines.append("当前无持仓")
    except Exception:
        pass

    return ok, " | ".join(lines)


def main() -> int:
    args = parse_args()
    cfg = make_config(args)

    target = "币安合约测试网 (testnet.binancefuture.com)" if cfg.sandbox else "币安合约主网 (fapi.binance.com)"
    print("=" * 78)
    print(f"  体检目标：{target}")
    print(f"  交易对：{cfg.symbol}   代理：{cfg.proxy or '直连'}   单格金额：{args.notional}U")
    print("  说明：本脚本只读，不会下单、不会改杠杆、不会改持仓模式")
    print("=" * 78)

    try:
        ex = build_ccxt_client(cfg)
    except SystemExit as exc:
        print(f"{FAIL} 创建客户端失败：{exc}")
        return 2

    # 每一关都独立收集结果，不要「第一关失败就退出」——
    # 用户拿到一份完整体检报告，比逐次试错快得多。
    # 例如网络不通时，第 3 关依然能报出「你的 --notional 低于最小名义额」，
    # 这样用户调一次网络回来，不用再因为参数问题多跑一轮。
    results = []

    ok1, msg1 = check_network(ex, cfg.symbol)
    print(f"{OK if ok1 else FAIL} 1/4 网络与行情：{msg1}")
    results.append(ok1)

    ok2, msg2 = check_clock(ex)
    print(f"{OK if ok2 else WARN} 2/4 时钟偏移：{msg2}")
    results.append(True)  # 时间偏差只警告，不算致命

    ok3, msg3 = check_market(ex, cfg.symbol, args.notional)
    print(f"{OK if ok3 else FAIL} 3/4 合约规格：{msg3}")
    results.append(ok3)

    ok4, msg4 = check_account(ex, cfg.symbol)
    print(f"{OK if ok4 else WARN} 4/4 账户与持仓：{msg4}")
    results.append(True)  # 没密钥不算失败，只是没查到

    print("-" * 78)
    print("  下一步：")
    if not ok1:
        print("    网络不通。国内直连主网请加 --proxy http://127.0.0.1:7890；")
        print("    或者先用 --sandbox 跑测试网（测试网一般可直连）。")
    elif ok3:
        print(f"    模拟盘：python grid_single.py {'--sandbox ' if cfg.sandbox else ''}--base-price 0")
        if has_credentials():
            print(f"    实盘  ：python grid_single.py {'--sandbox ' if cfg.sandbox else ''}"
                  f"--base-price 0 --live --notional {args.notional:g}")
        else:
            print("    实盘前先导出密钥：export BINANCE_KEY=... BINANCE_SECRET=...")
    else:
        print("    先把单格金额调到满足交易所最小名义额/最小下单量，再跑网格。")
    print("=" * 78)

    # 只要「网络」或「规格」有一关挂了，就返回非 0，方便脚本里 && 串联
    return 0 if (ok1 and ok3) else 1


if __name__ == "__main__":
    raise SystemExit(main())
