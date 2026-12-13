# -*- coding: utf-8 -*-
"""分段止盈 / 一键平仓 的离线单元测试（不联网、不下单）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + "/../sol_grid")
sys.path.insert(0, r"C:\Users\PP\WorkBuddy\2026-12-12-15-19-19\sol_grid")

from common import GridConfig, parse_tp_ladder, position_unrealized_ratio
from grid_single import SingleGridBot


def make_bot(ladder="5:30,10:30,15:100"):
    cfg = GridConfig(
        symbol="SOL/USDT:USDT", direction="long", offline=True,
        base_price=100.0, grid_pct=0.01, grid_count_down=20, grid_count_up=20,
        order_notional=100.0, max_open_levels=20, stop_loss_pct=0.5,
        tp_ladder=parse_tp_ladder(ladder), state_file=None,
        monitor_enabled=False, monitor_thread=False, log_console=False,
    )
    bot = SingleGridBot(cfg)
    return bot


def seed(bot, entries):
    """entries: [(idx, entry_price, qty), ...] 手工造持仓"""
    bot.state["positions"] = {}
    for i, (idx, entry, qty) in enumerate(entries):
        bot.state["positions"][str(idx)] = {
            "qty": qty, "entry": entry, "fee": 0.0, "notional": entry * qty, "tick": i,
        }
    bot.tick = len(entries)


def case(name, fn):
    try:
        fn()
        print(f"[PASS] {name}")
    except AssertionError as exc:
        print(f"[FAIL] {name}: {exc}")
        raise


def test_parse():
    assert parse_tp_ladder("") == ()
    assert parse_tp_ladder("5:30") == ((0.05, 0.3),)
    assert parse_tp_ladder("15:100，10:30, 5:30") == ((0.05, 0.3), (0.1, 0.3), (0.15, 1.0))
    assert parse_tp_ladder("5%:30%") == ((0.05, 0.3),)
    try:
        parse_tp_ladder("5-30")
        raise AssertionError("非法格式没有报错")
    except ValueError:
        pass


def test_no_trigger_below_first():
    bot = make_bot()
    seed(bot, [(0, 100.0, 1.0), (1, 99.0, 1.0)])
    bot._check_tp_ladder(101.0)          # 浮盈约 1.5%，未到 5%
    assert len(bot.state["positions"]) == 2, bot.state["positions"]
    assert bot.state["tp_done"] == []


def test_ladder_step1_and_2():
    bot = make_bot()
    # 4 档，成本约 98.5*4，浮盈 5% 需要价格 ~103.4
    seed(bot, [(0, 100.0, 1.0), (1, 99.0, 1.0), (2, 98.0, 1.0), (3, 97.0, 1.0)])
    price = 104.0                        # 浮盈 (104-98.5)/98.5 = 5.58%
    ratio = position_unrealized_ratio(bot.state["positions"], price, True)
    assert 0.05 <= ratio < 0.10, ratio

    bot._check_tp_ladder(price)
    left = len(bot.state["positions"])
    assert left == 3, f"第 1 级应平 30%(≈1 档)，剩 {left} 档"
    assert bot.state["tp_done"] == [0], bot.state["tp_done"]

    # 再涨到浮盈 >10%，触发第 2 级
    bot._check_tp_ladder(109.5)
    assert bot.state["tp_done"] == [0, 1], bot.state["tp_done"]
    assert len(bot.state["positions"]) < 3


def test_fifo_order_and_full_clear():
    bot = make_bot("5:100")
    seed(bot, [(0, 100.0, 1.0), (1, 99.0, 1.0)])
    bot._check_tp_ladder(106.0)          # ~6.6% > 5%，一级清空
    assert len(bot.state["positions"]) == 0
    assert bot.state["tp_done"] == [], "清空后阶梯要重置"


def test_no_double_trigger():
    bot = make_bot("3:50,6:50")
    seed(bot, [(0, 100.0, 1.0), (1, 100.0, 1.0), (2, 100.0, 1.0), (3, 100.0, 1.0)])
    bot._check_tp_ladder(104.0)          # 4% -> 只触发第 1 级
    assert bot.state["tp_done"] == [0], bot.state["tp_done"]
    n1 = len(bot.state["positions"])
    bot._check_tp_ladder(104.0)          # 同级不应重复触发
    assert bot.state["tp_done"] == [0] and len(bot.state["positions"]) == n1


def test_flatten_flag():
    bot = make_bot()
    seed(bot, [(0, 100.0, 1.0), (1, 99.0, 1.0)])
    bot._flatten_requested = True
    handled = bot._check_flatten(100.0)
    assert handled is True
    assert len(bot.state["positions"]) == 0, bot.state["positions"]
    assert bot._flatten_requested is False
    assert bot.state["stopped"] is False, "一键平仓不应停机"


def test_stop_loss_still_stops():
    bot = make_bot()
    seed(bot, [(0, 100.0, 1.0)])
    bot.levels = [95.0]                  # 止损线 = 95 * (1-0.5) = 47.5
    bot._risk_check(40.0)
    assert bot.state["stopped"] is True, bot.state


def test_spot_validation():
    try:
        GridConfig(symbol="SOL/USDT", direction="short", offline=True, base_price=100)
        raise AssertionError("现货做空没有被拒绝")
    except ValueError:
        pass
    cfg = GridConfig(symbol="SOL/USDT", direction="long", offline=True, base_price=100)
    assert cfg.is_spot and cfg.market_type == "spot"
    cfg2 = GridConfig(symbol="SOL/USDT:USDT", direction="long", offline=True, base_price=100)
    assert not cfg2.is_spot and cfg2.market_type == "swap"


if __name__ == "__main__":
    case("解析阶梯字符串", test_parse)
    case("未达首级不动作", test_no_trigger_below_first)
    case("逐级触发(5%/10%)", test_ladder_step1_and_2)
    case("一级清空并重置", test_fifo_order_and_full_clear)
    case("同级不重复触发", test_no_double_trigger)
    case("一键平仓不停机", test_flatten_flag)
    case("止损仍然停机", test_stop_loss_still_stops)
    case("现货校验", test_spot_validation)
    print("\n全部用例通过")
