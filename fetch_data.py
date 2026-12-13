#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fetch_data.py — 下载 SOL 历史 K 线，产出 backtest.py 能直接读的 CSV。

为什么需要这个脚本：
    backtest.py 只回放 CSV 或合成行情。合成行情能验证逻辑，但验证不了策略。
    真实数据里才有「横盘三天然后一次插针」这种合成器造不出来的形态。

用法：
    python fetch_data.py --check                      # 只测哪个交易所连得上，不下数据
    python fetch_data.py --days 30 --timeframe 1m     # 下最近 30 天的 1 分钟线
    python fetch_data.py --days 90 --timeframe 15m --out data/sol_15m.csv
    python fetch_data.py --check --proxy http://127.0.0.1:7890   # 走本地代理

    下完直接回测：
    python backtest.py --csv data/sol_1m.csv --direction both

【必须先看：网络限制】
    国内机房（含腾讯云 / 阿里云）访问 binance、okx、bybit 的公开行情接口
    大概率全部超时。这不是脚本的问题，是网络出口的问题。三条出路：
        1) 给服务器配代理，用 --proxy 指过去（或直接 export HTTPS_PROXY=...）
        2) 换国内的行情代理站，导出 CSV 后手工塞进 data/
        3) 从交易所网页的 K 线图导出 CSV，或从任何数据站下 CSV
    只要能拿到「带 close 列（或纯价格列）的 CSV」，backtest.py 都能读，
    列名识别是自动的，不需要是这里下载的格式。

【为什么不用 pandas】
    服务器上装 pandas 要多下载 40MB 依赖（还带 numpy），而这个脚本干的事
    只有「顺序翻页 + 去重 + 写 CSV」三件，标准库的 csv 模块完全够。
    回测器同理——它只是顺序遍历一个 float 列表。
    真正需要 pandas 的是「拿到 metrics.csv 之后做参数分析」那一步，
    那时候你在本地用 Excel 或 notebook 打开就行，不必污染服务器环境。

【时间基准】
    全部时间戳都是 UTC，CSV 里也不带时区后缀。
    交易所返回的就是 UTC 毫秒，混入本地时区会让「下载范围」和「你以为的范围」
    差 8 小时，而且不报错——这种静默错位比报错难查得多。
"""

from __future__ import annotations

import argparse
import csv
import datetime
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 时间周期 -> 毫秒。只列常用档位，需要别的自己加。
# 为什么用毫秒而不解析字符串：补数据时要用「上一根的收盘时间 + 周期」算下一页起点，
# 字符串没法做加法。
TIMEFRAME_MS: Dict[str, int] = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}

# 候选交易所，按「国内可达性 + 数据质量」粗排。
# 真实情况是全都可能连不上，所以 --check 会把每一个都试一遍并打印结果，
# 而不是默认一个然后失败退出。
#
# 这个顺序不是随便排的：实测（2026-12 国内网络）gate 可以直连，
# binance / okx / bybit / kucoin / mexc 全部 RequestTimeout。
# 但不同机房、不同时间会变，所以 auto 模式仍然全部试一遍，
# 不做「gate 优先直接信任」这种写死——换台机器结论可能完全相反。
CANDIDATES: Tuple[str, ...] = ("binance", "okx", "bybit", "gate", "kucoin", "mexc")

# 单次请求的最大 K 线根数。各所上限不同（币安 1000/1500，OKX 100，Bybit 1000），
# 统一按 1000 请求；遇到「limit 超限」的报错会自动降到 300 再试（见 fetch_rows）。
# 为什么不一开始就用 300：页数会多 3 倍，每页都要付一次限频等待，
# 总耗时反而更长。先用大的，被拒了再降，是最省时间的做法。
PAGE_LIMIT = 1000

# 分页上限。这是防死循环的保险丝：如果交易所返回的批次没有推进时间戳，
# while 循环会永远转下去，跑一小时才发现脚本卡住了。
MAX_PAGES = 2000


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="下载 SOL 历史 K 线到 CSV",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--symbol", default="SOL/USDT",
                   help="交易对。现货用 SOL/USDT，永续合约用 SOL/USDT:USDT")
    p.add_argument("--timeframe", default="1m", choices=tuple(TIMEFRAME_MS.keys()),
                   help="K 线周期")
    p.add_argument("--days", type=float, default=30.0,
                   help="取最近多少天（--since 优先）")
    p.add_argument("--since", default=None, help="起始时间，如 2026-11-01 或 2026-11-01 00:00")
    p.add_argument("--until", default=None, help="结束时间，默认现在")
    p.add_argument("--exchange", default="auto",
                   help="auto = 按候选顺序试到第一个能用的；也可指定 binance/okx/bybit/gate/kucoin/mexc")
    p.add_argument("--proxy", default=None,
                   help="代理地址，如 http://127.0.0.1:7890；不给则读环境变量 HTTPS_PROXY")
    p.add_argument("--timeout", type=float, default=15.0, help="单次请求超时秒数")
    p.add_argument("--out", default=None, help="输出 CSV 路径，默认按周期自动命名")
    p.add_argument("--max-pages", type=int, default=MAX_PAGES, help="分页上限（防死循环）")
    p.add_argument("--check", action="store_true", help="只测各交易所连通性，不下载")
    p.add_argument("--selftest", action="store_true",
                   help="离线自检：用假数据验证去重/补缺/写盘逻辑，不联网")
    return p.parse_args(argv)


# ---------------------------------------------------------------------------
# 时间工具
# ---------------------------------------------------------------------------


def to_ms(text: str) -> int:
    """把 '2026-11-01' 或 '2026-11-01 12:30' 转成毫秒时间戳（按 UTC 解释）。

    为什么按 UTC 而不是本地时区：
        交易所返回的 K 线时间是 UTC 毫秒。如果这里按本地时区解析，
        在国内 UTC+8 环境下起止时间会整体偏移 8 小时，下载范围跟你想的差一大截，
        而且这个错误不会报错，只会让回测样本悄悄错位。
    """
    text = text.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
        return int(dt.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)
    raise SystemExit(f"无法解析时间: {text!r}（支持 2026-11-01 / 2026-11-01 12:30 两种写法）")


def ms_to_text(ms: int) -> str:
    """毫秒时间戳 -> 'YYYY-MM-DD HH:MM:SS'（UTC）。

    输出统一用 UTC 且不带时区后缀，是为了让 CSV 简单可 grep。
    回测是按顺序回放的，时间戳只用于人看和排查缺口，不参与计算。
    """
    dt = datetime.datetime.fromtimestamp(ms / 1000, tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 交易所
# ---------------------------------------------------------------------------


def build_exchange(name: str, timeout: float, proxy: Optional[str]) -> Any:
    """构建 ccxt 实例。

    三个参数的必要性：
        enableRateLimit  开启后 ccxt 在每次请求前自动 sleep，不用自己算限频。
                         关掉它连着发请求，币安几十秒内就会回 418 封 IP。
        timeout          ccxt 的默认超时很长（有的所默认 10 分钟），
                         国内网络下会「卡住不报错」，看起来像脚本挂了。
        proxies          requests 的代理字典。ccxt 同步模式用的是 requests，
                         所以这个字段是生效的；异步模式（async_support）要用 aiohttp_proxy。
    """
    try:
        import ccxt
    except ImportError:
        raise SystemExit(
            "缺少 ccxt。请先安装：\n"
            "    source .venv/bin/activate && pip install -r requirements.txt\n"
            "或（不装 ccxt 也能回测，只是不能下载数据）：\n"
            "    python backtest.py --csv data/sample_sol_1m.csv"
        )

    if not hasattr(ccxt, name):
        raise SystemExit(f"ccxt 不认识交易所 {name!r}，可选：{', '.join(CANDIDATES)}")

    opts: Dict[str, Any] = {
        "enableRateLimit": True,
        "timeout": int(timeout * 1000),   # ccxt 用毫秒
    }
    if proxy:
        # 只设一个键。这里踩过一个坑：最初为了「兼容新老版本」把 proxies 和
        # httpsProxy 同时设上，结果 ccxt 直接抛
        #   ExchangeError: you have conflicting proxy settings
        # 也就是说重复设置不是「双保险」，而是直接报错。
        # 选 proxies 而不是 httpsProxy：它是 requests 原生字段，
        # 同步模式下所有 ccxt 4.x 版本都认，而 httpsProxy 是较新才有的。
        opts["proxies"] = {"http": proxy, "https": proxy}

    return getattr(ccxt, name)(opts)


def check_connectivity(timeout: float, proxy: Optional[str]) -> List[Tuple[str, bool, str]]:
    """逐个交易所拉一根 K 线，返回 [(名字, 是否可用, 说明)]。

    为什么用 fetch_ohlcv 而不是 fetch_time 或 fetch_status：
        只有 fetch_ohlcv 会先把「交易对精度表」（exchangeInfo）拉一遍，
        这才是真正要走的路径。fetch_time 成功了但 exchangeInfo 被墙，下载照样失败。
        用最短的调用测最长的链路，才测得准。
    """
    results: List[Tuple[str, bool, str]] = []
    for name in CANDIDATES:
        # 逐个串行试，不并发。并发能把 6 个 15 秒超时压到 15 秒，
        # 但代价是日志交错、错误信息分不清是哪个所发的，
        # 而 --check 的唯一价值就是「让你看清每个所的具体报错」，串行更合适。
        try:
            ex = build_exchange(name, timeout, proxy)
            rows = ex.fetch_ohlcv("SOL/USDT", "1h", limit=2)
            if not rows:
                results.append((name, False, "返回空数据（该交易对可能不存在）"))
            else:
                results.append((name, True, f"最新一根 {ms_to_text(rows[-1][0])} UTC"))
        except Exception as exc:      # 网络类异常种类很多，统一按「不可用」处理
            results.append((name, False, f"{type(exc).__name__}: {str(exc)[:90]}"))
    return results


def pick_exchange(preferred: str, timeout: float, proxy: Optional[str]) -> Tuple[Any, str]:
    """拿到一个可用的交易所实例。preferred='auto' 时按候选顺序试。

    为什么不「试到最后一个」而「试到第一个成功就停」：
        每个失败都要等满超时（15 秒 × 6 个 = 1.5 分钟），
        用户会以为程序死了。命中即停，失败才继续。
    """
    names = CANDIDATES if preferred == "auto" else (preferred,)
    errors: List[str] = []
    for name in names:
        try:
            ex = build_exchange(name, timeout, proxy)
            ex.fetch_ohlcv("SOL/USDT", "1h", limit=2)
            print(f"[交易所] 使用 {name}")
            return ex, name
        except Exception as exc:
            errors.append(f"  {name}: {type(exc).__name__}: {str(exc)[:100]}")
            print(f"[交易所] {name} 不可用，换下一个")
    print("\n[错误] 所有交易所都连不上：")
    print("\n".join(errors))
    print(
        "\n这不一定是脚本的问题。国内机房访问境外交易所的公开接口通常会被拦。\n"
        "请按以下顺序排查：\n"
        "  1) 确认服务器能上网：            curl -sS -m 8 https://api.binance.com/api/v3/time\n"
        "  2) 有代理的话加上：              --proxy http://127.0.0.1:7890\n"
        "  3) 还是不行就手工拿数据：从交易所网页导出 CSV，或从数据站下载，\n"
        "     然后把 CSV 放到 data/ 里直接回测（backtest.py 自动识别 close / price 列）：\n"
        "         python backtest.py --csv data/你的文件.csv --direction both"
    )
    raise SystemExit(2)


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------


def fetch_rows(ex: Any, symbol: str, timeframe: str, since_ms: int,
               until_ms: int, max_pages: int = MAX_PAGES) -> List[list]:
    """按时间往前翻页，把 [since, until] 区间内的 K 线全部抓下来。

    翻页的关键是「下一页从上一批最后一根的收盘时间开始」，
    而不是「上一批最后一根的开盘时间」。用开盘时间会重复抓同一根，
    虽然最后 dedupe 能兜住，但会白白多花一倍请求数（限频就白等了）。
    """
    tf_ms = TIMEFRAME_MS[timeframe]
    limit = PAGE_LIMIT
    cursor = since_ms
    rows: List[list] = []

    for page in range(max_pages):
        try:
            batch = ex.fetch_ohlcv(symbol, timeframe, since=cursor, limit=limit)
        except Exception as exc:
            # 「limit 超过该所上限」时降级重试。这类错误不该让整个下载失败，
            # 换个更小的 limit 继续就行——OKX 这种上限只有 100 的所，
            # 不降级就永远拿不到数据。
            if limit > 300 and is_limit_error(exc):
                print(f"  [提示] limit={limit} 不被接受，降到 300 重试")
                limit = 300
                continue
            raise

        if not batch:
            break

        rows.extend(batch)

        last_ts = batch[-1][0]
        next_cursor = last_ts + tf_ms
        # 只按时间判断是否结束，不按「本批条数 < limit」判断。
        # 这里踩过一个坑：最初写了 `if len(batch) < limit: break`，
        # 逻辑上「不满一页说明到底了」很合理，但 Gate 请求 1000 根只返回 999 根，
        # 于是一次就 break，30 天的数据只下到 999 根就「成功结束」了——
        # 不报错、不告警，看起来一切正常，实际上只拿到 16 小时。
        # 分页终止条件只有两个可靠的：拿到空批，或者时间越过了终点。
        if next_cursor > until_ms:
            break
        # 时间戳没推进 = 交易所忽略了 since 参数。不停会死循环。
        if next_cursor <= cursor:
            print(f"  [警告] 时间戳未推进（cursor={cursor}），提前结束，已拿 {len(rows)} 根")
            break
        cursor = next_cursor

        done = max(0, min(100, (cursor - since_ms) / max(1, until_ms - since_ms) * 100))
        # 进度用「已覆盖的时间跨度 / 总跨度」算，不用「已下载根数 / 预计根数」。
        # 后者在遇到缺口或交易所少给几根时会超过 100%，看起来像出 bug。
        # flush=True 是必须的：输出被重定向到文件时默认带缓冲，不加会一直看不到进度，
        # 让人以为卡死了，实际上只是在闷头下载。
        print(f"  第 {page + 1} 页  累计 {len(rows):>6} 根  进度 {done:5.1f}%  "
              f"到 {ms_to_text(last_ts)}", flush=True)

    # 切掉超出结束时间的尾部。交易所可能返回比 until 更晚的 K 线，
    # 留着会让回测样本比你要求的多一截，和别的批次不可比。
    return [r for r in rows if since_ms <= r[0] <= until_ms]


def is_limit_error(exc: Exception) -> bool:
    """判断异常是不是「单页根数超过该所上限」。

    这里踩过一个坑：最初写成 `"limit" in msg or "invalid" in msg`，
    结果 Gate 返回的 "INVALID_PARAM_VALUE: Candlestick too long ago"
    被误判成限流错误，于是把 limit 从 1000 降到 300 再试——
    真正的错误（时间太早）被掩盖成了另一个错误，排查时完全看错方向。
    现在要求「同时」出现 limit 和「超限类词」，宁可漏判也不要误判：
    漏判只是让异常往上抛（会带原始信息），误判会把真正的原因盖掉。
    """
    msg = str(exc).lower()
    return "limit" in msg and any(
        w in msg for w in ("invalid", "exceed", "must be", "too large", "range")
    )


def is_too_old_error(exc: Exception) -> bool:
    """判断异常是不是「起始时间超出交易所保留范围」。

    不同交易所的说法完全不一样：
        gate   "Candlestick too long ago. Maximum 10000 points ago are allowed"
        binance "startTime is too old"
        okx    "Parameter ts is invalid"
    这类错误必须单独处理（自动收窄时间范围重试），混进通用异常里就只剩一个崩溃了。
    """
    msg = str(exc).lower()
    return ("too long ago" in msg) or ("too old" in msg) or ("maximum" in msg and "ago" in msg)


def fetch_with_fallback(ex: Any, symbol: str, timeframe: str, since_ms: int,
                        until_ms: int, max_pages: int) -> Tuple[List[list], int]:
    """下载，遇到「时间太早」自动收窄起点重试。返回 (行, 实际起始时间)。

    为什么要自动收窄而不是直接报错退出：
        用户要 30 天 1m 数据，Gate 只留最近 10000 根（约 6.9 天）。
        直接失败等于什么都没给；自动收窄至少能拿到 6.9 天，
        而且下面会明确打印「实际范围比你要求的短」，不会让人误以为拿到了 30 天。
        静默截断才是危险的，明确告知后截断是可接受的。
    """
    tf_ms = TIMEFRAME_MS[timeframe]
    try:
        return fetch_rows(ex, symbol, timeframe, since_ms, until_ms, max_pages), since_ms
    except Exception as exc:
        if not is_too_old_error(exc):
            raise
        # 留 100 根的余量。交易所说的是「10000 根以内」，
        # 但取整到正好 10000 会被判为越界（边界按 >= 算），实测必须留余量。
        max_span = 9_900 * tf_ms
        new_since = max(since_ms, until_ms - max_span)
        got_days = (until_ms - new_since) / 86_400_000
        want_days = (until_ms - since_ms) / 86_400_000
        print(f"\n  [提示] 该交易所不保留这么早的 {timeframe} 数据"
              f"（通常上限约 10000 根）。")
        print(f"         要求 {want_days:.1f} 天，自动改为最近 {got_days:.1f} 天重试。")
        print(f"         想覆盖更长区间，请把 --timeframe 调大（如 15m / 1h）。\n")
        return fetch_rows(ex, symbol, timeframe, new_since, until_ms, max_pages), new_since


def dedupe(rows: List[list]) -> List[list]:
    """按时间戳去重并按时间升序。

    去重的必要性：翻页时相邻两批在边界上很容易有 1 根重叠，重复的 K 线
    会让回测把同一段价格走两遍，凭空多出一次穿越和一笔成交。
    这种错误在结果里看不出来（只是收益高了一点），所以必须在这里掐掉。
    """
    seen: Dict[int, list] = {}
    for r in rows:
        if len(r) < 5:
            continue                      # 缺列的行直接丢，不让它污染统计
        seen[int(r[0])] = r
    return [seen[k] for k in sorted(seen)]


def find_gaps(rows: List[list], tf_ms: int) -> List[Tuple[int, int]]:
    """找出时间序列里的缺口，返回 [(缺口起点, 缺失根数)]。

    为什么一定要看缺口：
        交易所维护时会丢历史，或者下载中途断网重连，中间就缺一段。
        回测里缺口表现为「价格瞬间跳过去」，如果这段正好跨过几个档位，
        会算出一笔根本不存在的成交。dataset 有问题时，
        所有参数对比的结论都是废的，所以这一步不能省。
    """
    gaps: List[Tuple[int, int]] = []
    for prev, cur in zip(rows, rows[1:]):
        delta = cur[0] - prev[0]
        if delta > tf_ms:
            missing = delta // tf_ms - 1
            if missing > 0:
                gaps.append((prev[0], int(missing)))
    return gaps


def write_csv(path: str, rows: List[list]) -> None:
    """写 CSV：timestamp,open,high,low,close,volume。

    列名用 close 而不是 price，是为了让 backtest.py 的第一优先级探测直接命中
    （它优先找 close 列，其次 price，最后才靠「最右一列是数字」猜）。
    写 utf-8 不带 BOM：Linux 服务器上用 pandas / awk 读都省事。
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        # lineterminator 必须显式给 "\n"。
        # csv.writer 的默认值是 "\r\n"，在 Windows 上写出来就是 CRLF；
        # 拿到 Linux 上用 awk / head 处理时，每行尾部会多一个 ^M，
        # 而 Python 的 csv 读回来是正常的——也就是说这个坑只在用 shell 工具时才暴露，
        # 排查时很难联想到换行符。数据文件统一 LF，两边都不会出问题。
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for r in rows:
            # 价格去掉尾随零：53.300000 写成 53.3，文件小一半，肉眼比对也容易。
            # 只在有小数点的前提下 rstrip，避免把 100 变成 1。
            # volume 用 str() 直接写，不做精度处理——成交量列不参与回测计算，
            # 保持原样比「格式化得好看」更重要。
            writer.writerow([ms_to_text(r[0])] + [f"{v:.6f}".rstrip("0").rstrip(".")
                                                 if isinstance(v, float) else v
                                                 for v in r[1:6]])


# ---------------------------------------------------------------------------
# 自检（离线）
# ---------------------------------------------------------------------------


def selftest() -> int:
    """用假数据把「去重 -> 查缺口 -> 写盘」跑一遍，不联网。

    为什么要有这个：到了服务器上，真正容易出问题的不是网络（网络问题一眼可见），
    而是写盘权限、时间戳格式这类静默问题。--selftest 能在 1 秒内证明
    「这段代码在本机环境下是好的」，把变量缩小到只剩网络。
    """
    tf = 60_000
    base = to_ms("2026-11-01")
    # 故意造三种脏数据：重复、乱序、缺 3 根
    fake = [
        [base + tf * 0, 1.0, 1.2, 0.9, 1.1, 100],
        [base + tf * 1, 1.1, 1.3, 1.0, 1.2, 110],
        [base + tf * 1, 1.1, 1.3, 1.0, 1.2, 110],   # 重复
        [base + tf * 5, 1.2, 1.4, 1.1, 1.3, 120],   # 缺 2,3,4
        [base + tf * 2, 1.2, 1.5, 1.2, 1.4, 130],   # 乱序
    ]
    clean = dedupe(fake)
    gaps = find_gaps(clean, tf)

    ok = True
    if len(clean) != 4:
        print(f"[FAIL] 去重后应有 4 根，实际 {len(clean)}")
        ok = False
    if [r[0] for r in clean] != sorted(r[0] for r in clean):
        print("[FAIL] 结果未按时间升序")
        ok = False
    if not gaps or gaps[0][1] != 2:
        print(f"[FAIL] 缺口检测错误：{gaps}")
        ok = False

    out = os.path.join("data", "_selftest.csv")
    try:
        write_csv(out, clean)
        with open(out, "r", encoding="utf-8") as fh:
            lines = fh.read().strip().splitlines()
        if len(lines) != 5:      # 表头 + 4 行
            print(f"[FAIL] CSV 应有 5 行，实际 {len(lines)}")
            ok = False
        print(f"[OK] 写盘成功: {out}")
    except Exception as exc:
        print(f"[FAIL] 写盘失败: {type(exc).__name__}: {exc}（检查目录权限）")
        ok = False
    finally:
        if os.path.exists(out):
            os.remove(out)       # 自检产物不留垃圾

    print(f"[OK] 去重 {len(fake)} -> {len(clean)} 行，检出缺口 {len(gaps)} 处")
    print("自检" + ("通过" if ok else "失败"))
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def main() -> int:
    args = parse_args()

    if args.selftest:
        return selftest()

    # 代理：命令行优先，其次环境变量。环境变量的好处是不用把代理地址
    # 写进命令行历史（很多公司代理地址带账号密码）。
    proxy = args.proxy or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")

    if args.check:
        print(f"检测 {len(CANDIDATES)} 个交易所的连通性"
              f"{'（走代理 ' + proxy + '）' if proxy else '（直连）'} ...\n")
        results = check_connectivity(args.timeout, proxy)
        for name, ok, note in results:
            print(f"  {'✓' if ok else '✗'} {name:<8} {note}")
        usable = [n for n, ok, _ in results if ok]
        print()
        if usable:
            print(f"可用: {', '.join(usable)}")
            print(f"下载示例: python fetch_data.py --exchange {usable[0]} "
                  f"--days 30 --timeframe 1m")
            return 0
        print("全部不可用。请配代理，或按上面提示手工准备 CSV。")
        return 2

    since_ms = to_ms(args.since) if args.since else int(
        (datetime.datetime.now(tz=datetime.timezone.utc).timestamp() - args.days * 86400) * 1000
    )
    until_ms = to_ms(args.until) if args.until else int(
        datetime.datetime.now(tz=datetime.timezone.utc).timestamp() * 1000
    )
    if since_ms >= until_ms:
        raise SystemExit(f"起始时间({ms_to_text(since_ms)}) 不早于结束时间({ms_to_text(until_ms)})")

    tf_ms = TIMEFRAME_MS[args.timeframe]
    # 预计根数只用来给用户一个「大概要等多久」的预期，不参与任何校验。
    # 实际会少一些：交易所的最新一根 K 线还没走完，而且缺口会少几根。
    # 所以这里不用它来判断「下载是否完整」——完整性靠上面的缺口检测。
    expect = int((until_ms - since_ms) / tf_ms)

    print("=" * 68)
    print(f"  交易对: {args.symbol}    周期: {args.timeframe}")
    print(f"  区间:   {ms_to_text(since_ms)} ~ {ms_to_text(until_ms)} (UTC)")
    print(f"  预计:   {expect} 根")
    # 把代理显式打出来：走没走代理对「能不能连通」是决定性因素，
    # 但它是隐式生效的，不打印的话排查时根本不知道自己其实在走代理
    print(f"  代理:   {proxy if proxy else '直连（未设置 --proxy / HTTPS_PROXY）'}")
    print("=" * 68)

    ex, name = pick_exchange(args.exchange, args.timeout, proxy)
    try:
        rows, since_ms = fetch_with_fallback(
            ex, args.symbol, args.timeframe, since_ms, until_ms, args.max_pages
        )
    except SystemExit:
        raise
    except Exception as exc:
        # 不给用户看一屏 traceback：这里能发生的错误就那么几种，
        # 直接说清楚比让人对着堆栈猜有用得多。
        raise SystemExit(
            f"[错误] 下载失败: {type(exc).__name__}: {str(exc)[:200]}\n"
            f"  常见原因：\n"
            f"    1) 交易对写法不对（现货 SOL/USDT，永续合约 SOL/USDT:USDT）\n"
            f"    2) 该交易所没有这个周期的数据\n"
            f"    3) 触发限频，等 1 分钟重试即可\n"
            f"    4) 网络中断（先跑 python fetch_data.py --check）"
        )
    if not rows:
        raise SystemExit("没有拿到任何 K 线。检查 --symbol 是否正确（现货 vs 合约的写法不同）")

    clean = dedupe(rows)
    gaps = find_gaps(clean, tf_ms)

    out = args.out or f"data/sol_{args.timeframe}.csv"
    write_csv(out, clean)

    closes = [r[4] for r in clean]
    print()
    print("=" * 68)
    print(f"  已保存: {out}")
    print(f"  根数:   {len(clean)}（抓取 {len(rows)}，去重掉 {len(rows) - len(clean)}）")
    print(f"  区间:   {ms_to_text(clean[0][0])} ~ {ms_to_text(clean[-1][0])} (UTC)")
    print(f"  价格:   {min(closes):.4f} ~ {max(closes):.4f}"
          f"（首 {closes[0]:.4f} → 末 {closes[-1]:.4f}，"
          f"{(closes[-1] / closes[0] - 1) * 100:+.2f}%）")
    if gaps:
        total_missing = sum(n for _, n in gaps)
        print(f"  ⚠ 缺口: {len(gaps)} 处，共缺 {total_missing} 根"
              f"（最大一处缺 {max(n for _, n in gaps)} 根）")
        for ts, n in gaps[:5]:
            print(f"      {ms_to_text(ts)} 之后缺 {n} 根")
        if len(gaps) > 5:
            print(f"      ... 另有 {len(gaps) - 5} 处")
        print("  缺口会让回测把跨缺口的价格跳变当成真实穿越，结论会偏乐观，建议换数据源。")
    else:
        print("  连续性: 无缺口，可直接回测")
    print("=" * 68)
    # 结尾直接把下一步命令打出来，不让人翻文档。
    # 下载完之后最容易犯的错是「用错方向、错格宽直接看结论」，
    # 所以这里给的是最保守的 --direction both，先看两边差异再谈优化。
    print(f"\n下一步: python backtest.py --csv {out} --direction both")
    return 0


if __name__ == "__main__":
    sys.exit(main())
