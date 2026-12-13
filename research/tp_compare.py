"""把三种止盈触发口径放在同一套撮合、同一份数据上跑，输出可比表格。

为什么单独写一个脚本而不是给 backtest.py 加参数：
    这里要回答的是「口径之间差多少」，不是「某个参数好不好」。
    必须保证：价格序列完全相同、网格参数完全相同、只有止盈触发逻辑不同；
    还要一次跑完多个窗口 × 多个口径 × 多个触发线，最后并排列出来。
    backtest.py 是给单次使用的，塞进来会让它变成一个四不像。

用法：
    python research/tp_compare.py            # 全部窗口
    python research/tp_compare.py --windows 急跌 V反转
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from common import GridConfig          # noqa: E402
from backtest import run_backtest      # noqa: E402

DATA = os.path.join(ROOT, "data", "sol_1h.csv")
WINDOW_BARS = 500


# ---------------------------------------------------------------------------
# 1. 数据窗口
# ---------------------------------------------------------------------------
def load_series(path: str = DATA) -> Tuple[List[str], List[float]]:
    with open(path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    return [r["timestamp"] for r in rows], [float(r["close"]) for r in rows]


def build_windows(ts: List[str], px: List[float]) -> List[Dict[str, Any]]:
    """挑 5 段真实行情，每段都代表一种「止盈会怎么被考验」的处境。

    为什么固定 500 根（约 21 天）：
        网格的生命周期通常就是几周。窗口太长，价格必然跑出网格区间，
        后面几百根全在「区间外禁止开仓」里空转，比较结果会被稀释成噪声。
    """
    m = WINDOW_BARS
    out: List[Dict[str, Any]] = []

    def add(name: str, i: int, note: str) -> None:
        w = px[i:i + m]
        out.append({
            "name": name, "prices": w, "note": note,
            "from": ts[i], "to": ts[min(i + m - 1, len(ts) - 1)],
            "chg": (w[-1] / w[0] - 1) * 100,
            "min": min(w), "max": max(w),
        })

    # 全段最大跌幅 / 最大涨幅（按 500 根滚动、步长 12 找）
    best_dn = min(((px[i + m - 1] / px[i] - 1), i) for i in range(0, len(px) - m, 12))
    best_up = max(((px[i + m - 1] / px[i] - 1), i) for i in range(0, len(px) - m, 12))
    add("急跌", best_dn[1], "单边下跌，网格一路接货，止盈几乎不可能触发")

    # V 型：跌 15% 以上又基本收回
    cands = []
    for i in range(0, len(px) - m, 12):
        w = px[i:i + m]
        if min(w) < w[0] * 0.85 and abs(w[-1] / w[0] - 1) < 0.06:
            cands.append((min(w) / w[0], i))
    if cands:
        add("V反转", min(cands)[1], "先跌后收回，止盈能否在反弹里兑现是关键")

    add("急涨", best_up[1], "单边上涨，考验「卖太早」的机会成本")

    # 横盘：净变动小但振幅不小
    chop = None
    for i in range(0, len(px) - m, 12):
        w = px[i:i + m]
        chg = abs(w[-1] / w[0] - 1)
        rng = (max(w) - min(w)) / min(w)
        if chg < 0.05 and rng > 0.18 and (chop is None or rng > chop[0]):
            chop = (rng, i)
    if chop:
        add("横盘", chop[1], "来回震荡，止盈越勤越赚，但手续费也越吃越多")

    # 闪崩：最近一次单根 -6% 附近，往前 200 根取窗口
    crash_idx = min(range(1, len(px)), key=lambda i: px[i] / px[i - 1])
    start = max(0, crash_idx - 200)
    add("闪崩", start, f"含单根 {px[crash_idx] / px[crash_idx - 1] * 100 - 100:.1f}% 的急跌")
    return out


def synthetic_gap() -> Dict[str, Any]:
    """合成一段「一根 -10% 的闪崩，然后 300 根 V 型收回」。

    真实数据里单根跌幅最多只有 -6.9%，插针深度不够，
    而「止盈口径在插针里会不会被误触发 / 能不能吃到反弹」正是最想看的。
    """
    import random
    rng = random.Random(7)
    px = [100.0]
    for _ in range(200):
        px.append(px[-1] * (1 + rng.gauss(0.0002, 0.003)))
    px.append(px[-1] * 0.90)            # 插针 -10%
    for _ in range(300):
        px.append(px[-1] * (1 + rng.gauss(0.0012, 0.004)))
    return {"name": "合成闪崩", "prices": px, "note": "单根 -10% 后 V 型收回",
            "from": "synth", "to": "synth",
            "chg": (px[-1] / px[0] - 1) * 100, "min": min(px), "max": max(px)}


# ---------------------------------------------------------------------------
# 2. 待比较的口径
# ---------------------------------------------------------------------------
# 触发线怎么定的（重要，否则数字不可比）：
#   格宽 0.5%，一手 20U。level 口径 1.5% = 3 个格宽，即「比一次正常网格止盈多赚 3 倍」；
#   step 口径 1.5% 同理，取同样的 3 个格宽；avg 口径的浮盈率天然大于价格涨幅
#   （均价在现价下方），所以 2% 附近对应的价格移动也在 3~4 个格宽。
#   三个口径都给了「宽松 / 激进」两档，避免只拿一个恰好合身的参数去证明谁更好。
MODES: List[Dict[str, Any]] = [
    {"name": "无（纯网格）", "kw": dict(tp_mode="avg", tp_ladder=())},
    {"name": "A 整体浮盈 2/5/10", "kw": dict(
        tp_mode="avg", tp_ladder=((0.02, 0.3), (0.05, 0.3), (0.10, 1.0)))},
    {"name": "A 整体浮盈 1/2/4", "kw": dict(
        tp_mode="avg", tp_ladder=((0.01, 0.3), (0.02, 0.3), (0.04, 1.0)))},
    {"name": "B 逐档 1.5%", "kw": dict(tp_mode="level", tp_level_pct=0.015)},
    {"name": "B 逐档 3.0%", "kw": dict(tp_mode="level", tp_level_pct=0.030)},
    {"name": "C 价格阶梯 1.5%×2档", "kw": dict(
        tp_mode="step", tp_step_pct=0.015, tp_step_levels=2)},
    {"name": "C 价格阶梯 3.0%×1档", "kw": dict(
        tp_mode="step", tp_step_pct=0.030, tp_step_levels=1)},
]


def kw_for(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """取出某个口径的构造参数（含参照组要覆盖的 grid_pct）。"""
    kw = dict(cfg["kw"])
    if cfg.get("grid_pct"):
        kw["grid_pct"] = cfg["grid_pct"]
    return kw


def make_cfg(prices: List[float], kw: Dict[str, Any],
             direction: str = "long") -> GridConfig:
    base = dict(
        symbol="SOL/USDT:USDT", offline=True, dry_run=True, state_file=None,
        base_price=prices[0], grid_pct=0.005,
        grid_count_down=50, grid_count_up=50, order_notional=20.0,
        max_open_levels=8, leverage=1, stop_loss_pct=0.15,
        poll_interval=0.0, direction=direction,
        log_dir=os.path.join(ROOT, "logs"), log_file="", log_level="ERROR",
        log_console=False, log_every_ticks=1, snapshot_every=0,
        monitor_enabled=True, monitor_buy_trigger=4, monitor_thread=False,
    )
    base.update(kw)
    return GridConfig(**base)


def run_window(prices: List[float], kw: Dict[str, Any],
               direction: str = "long") -> Dict[str, Any]:
    return run_backtest(prices, make_cfg(prices, kw, direction))[0]


# ---------------------------------------------------------------------------
# 3. 输出
# ---------------------------------------------------------------------------
HEAD = ("口径", "盈亏U", "收益率%", "成交", "平仓", "胜率%", "回撤%", "峰值档", "期末档", "停机")


def fmt_row(name: str, m: Dict[str, Any]) -> str:
    return (f"{name:<20s}{m['total_pnl']:>9.2f}{m['return_pct']:>9.2f}"
            f"{m['trades']:>6d}{m['closes']:>6d}{m['win_rate']:>7.1f}"
            f"{m['max_drawdown_pct']:>8.2f}{m['peak_levels']:>7d}"
            f"{m['open_levels_end']:>7d}{'是' if m['stopped'] else '—':>5s}")


def print_head() -> None:
    print(f"{HEAD[0]:<20s}{HEAD[1]:>9s}{HEAD[2]:>9s}{HEAD[3]:>6s}{HEAD[4]:>6s}"
          f"{HEAD[5]:>7s}{HEAD[6]:>8s}{HEAD[7]:>7s}{HEAD[8]:>7s}{HEAD[9]:>5s}")


def sweep_configs() -> List[Dict[str, Any]]:
    """触发线扫描：每个口径给一串由紧到松的触发线。

    为什么要扫而不是只挑一个：
        只报一个参数，等于让参数替我选结论。扫描能顺便回答
        「这个口径到底有没有效」——如果整条曲线都和「纯网格」重合，
        说明它在这个网格结构里根本没被触发，而不是「参数没调好」。
    """
    out: List[Dict[str, Any]] = []
    for x in (0.5, 1.0, 1.5, 2.0, 3.0, 5.0):
        out.append({"name": f"A 浮盈{x:g}%全平", "mode": "A", "x": x,
                    "kw": dict(tp_mode="avg", tp_ladder=((x / 100, 1.0),))})
    for x in (0.5, 0.75, 1.0, 1.5, 2.0, 3.0):
        out.append({"name": f"B 逐档{x:g}%", "mode": "B", "x": x,
                    "kw": dict(tp_mode="level", tp_level_pct=x / 100)})
    for x in (0.5, 1.0, 1.5, 2.0, 3.0):
        out.append({"name": f"C 阶梯{x:g}%×1档", "mode": "C", "x": x,
                    "kw": dict(tp_mode="step", tp_step_pct=x / 100, tp_step_levels=1)})
    return out


def run_sweep(windows: List[Dict[str, Any]]) -> None:
    cfgs = sweep_configs()
    base = [run_window(w["prices"], dict(STUDY[0]["kw"])) for w in windows]

    names = [w["name"] for w in windows]
    print("=" * 104)
    print("触发线扫描（数字=该窗口收益率%，括号内为最大回撤%）")
    head = f"{'口径':<20s}" + "".join(f"{n:>13s}" for n in names) + f"{'均值':>9s}"
    print(head)
    print(f"{'纯网格（对照）':<20s}"
          + "".join(f"{m['return_pct']:>7.2f}({m['max_drawdown_pct']:>4.1f})" for m in base)
          + f"{sum(m['return_pct'] for m in base) / len(base):>9.2f}")

    for cfg in cfgs:
        cells, rets = [], []
        for w in windows:
            m = run_window(w["prices"], dict(cfg["kw"]))
            rets.append(m["return_pct"])
            cells.append(f"{m['return_pct']:>7.2f}({m['max_drawdown_pct']:>4.1f})")
        print(f"{cfg['name']:<20s}" + "".join(f"{c:>13s}" for c in cells)
              + f"{sum(rets) / len(rets):>9.2f}")
    print()


def roll_windows(ts: List[str], px: List[float], m: int = WINDOW_BARS) -> List[Dict[str, Any]]:
    """把整段历史切成不重叠的等长窗口。

    为什么不重叠：重叠窗口的收益高度相关，把它们平均一遍会让人误以为
    「样本很多、结论很稳」，实际上只是同一段行情被数了很多遍。
    """
    out = []
    for i in range(0, len(px) - m + 1, m):
        w = px[i:i + m]
        out.append({
            "name": f"{ts[i][:10]}", "prices": w,
            "from": ts[i], "to": ts[i + m - 1],
            "chg": (w[-1] / w[0] - 1) * 100, "min": min(w), "max": max(w),
        })
    return out


def regime(chg: float) -> str:
    if chg <= -10:
        return "跌市"
    if chg >= 10:
        return "涨市"
    return "横盘"


# 滚动研究用的口径。比 MODES 多两行「纯网格、但格宽直接调到止盈线」——
# 这是 B 口径最容易被误读的地方：B 3% 看着像「加了止盈」，其实等价于
# 「止盈放宽到 3%，但加仓间距仍是 0.5%」。没有这两行参照，
# 就会把「格宽调大」的功劳算到「止盈口径」头上。
STUDY: List[Dict[str, Any]] = [
    {"name": "纯网格 0.5%", "kw": dict(tp_mode="avg", tp_ladder=())},
    {"name": "A 整体 2/5/10", "kw": dict(
        tp_mode="avg", tp_ladder=((0.02, 0.3), (0.05, 0.3), (0.10, 1.0)))},
    {"name": "B 逐档 1.5%", "kw": dict(tp_mode="level", tp_level_pct=0.015)},
    {"name": "B 逐档 3.0%", "kw": dict(tp_mode="level", tp_level_pct=0.030)},
    {"name": "C 阶梯 1.5%×2档", "kw": dict(
        tp_mode="step", tp_step_pct=0.015, tp_step_levels=2)},
    {"name": "C 阶梯 3.0%×1档", "kw": dict(
        tp_mode="step", tp_step_pct=0.030, tp_step_levels=1)},
    {"name": "[参照] 纯网格 1.5%", "kw": dict(tp_mode="avg", tp_ladder=()), "grid_pct": 0.015},
    {"name": "[参照] 纯网格 3.0%", "kw": dict(tp_mode="avg", tp_ladder=()), "grid_pct": 0.030},
]


def run_study(ts: List[str], px: List[float], direction: str = "long") -> None:
    wins = roll_windows(ts, px)
    print("=" * 104)
    print(f"全样本滚动：{len(wins)} 段不重叠的 {WINDOW_BARS} 根 1h（每段约 21 天），"
          f"{'做多' if direction == 'long' else '做空'}，格宽 0.5%，8 档，单格 20U，止损 15%")
    print(f"样本区间 {wins[0]['from']} → {wins[-1]['to']}"
          f"（SOL {px[0]:.1f} → {px[-1]:.1f}，共 {(px[-1] / px[0] - 1) * 100:+.0f}%）")

    base_key = STUDY[0]["name"]
    base = {}
    for w in wins:
        base[w["name"]] = run_window(w["prices"], dict(STUDY[0]["kw"]), direction)

    print()
    head = (f"{'口径':<18s}{'累计盈亏U':>10s}{'均值收益%':>10s}{'中位数%':>9s}{'最差窗口%':>10s}"
            f"{'均值回撤%':>10s}{'最差回撤%':>10s}{'均成交':>8s}{'止盈平档':>9s}"
            f"{'跑赢基准':>9s}{'真正生效':>9s}")
    print(head)
    print("-" * 92)

    for cfg in STUDY:
        rets, dds, trades, tpc, pnls, beat, fired = [], [], [], [], [], 0, 0
        for w in wins:
            m = run_window(w["prices"], kw_for(cfg), direction)
            b = base[w["name"]]
            rets.append(m["return_pct"])
            dds.append(m["max_drawdown_pct"])
            trades.append(m["trades"])
            pnls.append(m["total_pnl"])
            tpc.append(m.get("tp_closes", 0))
            if m["return_pct"] > b["return_pct"] + 1e-9:
                beat += 1
            if m.get("tp_closes", 0) > 0:
                fired += 1
        n = len(wins)
        rets_sorted = sorted(rets)
        med = (rets_sorted[n // 2] if n % 2 else
               (rets_sorted[n // 2 - 1] + rets_sorted[n // 2]) / 2)
        print(f"{cfg['name']:<18s}{sum(pnls):>10.2f}{sum(rets) / n:>10.2f}{med:>9.2f}{min(rets):>10.2f}"
              f"{sum(dds) / n:>10.2f}{max(dds):>10.2f}{sum(trades) / n:>8.1f}"
              f"{sum(tpc):>9d}{beat:>7d}/{n:<2d}{fired:>7d}/{n:<2d}")

    # 按行情分类：止盈口径的适用场景差异主要藏在这三列里
    print()
    print(f"{'口径':<18s}{'跌市均值%':>10s}{'横盘均值%':>10s}{'涨市均值%':>10s}"
          f"{'跌市样本':>9s}{'横盘样本':>9s}{'涨市样本':>9s}")
    buckets = {"跌市": [], "横盘": [], "涨市": []}
    for w in wins:
        buckets[regime(w["chg"])].append(w)
    for cfg in STUDY:
        agg = {}
        for key, ws in buckets.items():
            vals = []
            for w in ws:
                vals.append(run_window(w["prices"], kw_for(cfg), direction)["return_pct"])
            agg[key] = (sum(vals) / len(vals)) if vals else float("nan")
        print(f"{cfg['name']:<18s}{agg['跌市']:>10.2f}{agg['横盘']:>10.2f}{agg['涨市']:>10.2f}"
              f"{len(buckets['跌市']):>9d}{len(buckets['横盘']):>9d}{len(buckets['涨市']):>9d}")
    print()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--windows", nargs="*", help="只跑指定窗口名")
    ap.add_argument("--sweep", action="store_true", help="额外跑触发线扫描")
    ap.add_argument("--only-sweep", action="store_true", help="只跑扫描")
    ap.add_argument("--study", action="store_true", help="只跑全样本滚动研究")
    ap.add_argument("--direction", default="long", choices=("long", "short"))
    ap.add_argument("--out", default=os.path.join(ROOT, "results", "tp_modes.csv"))
    args = ap.parse_args(argv)

    ts, px = load_series()
    if args.study:
        run_study(ts, px, args.direction)
        return 0
    windows = build_windows(ts, px) + [synthetic_gap()]
    if args.windows:
        windows = [w for w in windows if w["name"] in args.windows]

    if args.sweep or args.only_sweep:
        run_sweep(windows)
        if args.only_sweep:
            return 0

    rows: List[Dict[str, Any]] = []
    for w in windows:
        print("=" * 104)
        print(f"【{w['name']}】{w['from']} → {w['to']}  "
              f"首 {w['prices'][0]:.2f} → 末 {w['prices'][-1]:.2f}"
              f"（{w['chg']:+.1f}%）  区间 [{w['min']:.2f}, {w['max']:.2f}]")
        print(f"  {w['note']}")
        print_head()
        for mode in STUDY:
            m = run_window(w["prices"], kw_for(mode))
            print(fmt_row(mode["name"], m))
            rows.append({"window": w["name"], "mode": mode["name"],
                         "chg": round(w["chg"], 2), **{
                             k: (round(v, 4) if isinstance(v, float) else v)
                             for k, v in m.items() if k != "stop_reason"}})
        print()

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    keys = ["window", "mode", "chg", "total_pnl", "return_pct", "trades", "closes",
            "win_rate", "max_drawdown_pct", "peak_levels", "open_levels_end", "stopped"]
    with open(args.out, "w", newline="", encoding="utf-8") as fh:
        wr = csv.DictWriter(fh, fieldnames=keys, extrasaction="ignore")
        wr.writeheader()
        for r in rows:
            wr.writerow(r)
    print(f"明细已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
