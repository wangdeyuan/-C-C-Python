# -*- coding: utf-8 -*-
"""
grid_dual.py — SOL 双向网格交易策略（多空同时跑）
================================================================================

【一句话定义】
    在同一套网格档位上，同时运行「多头网格」和「空头网格」两条独立流水线：
        多头：下穿第 i 档买入，上穿第 i+1 档卖出（低买高卖）
        空头：上穿第 i 档开空，下穿第 i-1 档平空（高卖低买）
    两条线各自记账、各自止盈、互不干扰。所以不管价格往上还是往下，
    总有一个方向在赚钱。

【和单向网格的关键区别】
    单向网格只有「价格回来」才能兑现利润，一旦单边跌下去就是纯套牢。
    双向网格多了一个「价格继续跌，空头网格在赚」的补偿通道，
    因此在震荡幅度大、方向不明的行情里，资金曲线比单向平滑得多。

    但代价是：
        1) 保证金占用翻倍（同样档数，双边持仓需要的钱是单边的 2 倍）
        2) 单边趋势里，逆势的那一边会持续加仓并浮亏，趋势越强亏越多
        3) 多空同时持仓时，手续费消耗也是翻倍的

【运行原理（以 base=150、格宽 1%、上下各 3 档为例，索引 0 最低、6 最高）】

    上穿第 i 档（价格从下往上穿过）：
        - 平掉第 i-1 档的多头持仓（多头止盈）
        - 开一张第 i 档的空单（空头建仓，i 必须 >= 1）

    下穿第 i 档（价格从上往下穿过）：
        - 买入第 i 档（多头建仓，i 必须 <= N-2）
        - 平掉第 i+1 档的空头持仓（空头止盈）

    注意「第 0 档不做空、第 N-1 档不做多」：
        最底部那一档做空没有更低的档位可以平仓，最顶部那一档做多
        没有更高的档位可以卖出，所以两端的档位只参与单边。

【仓位形态示例】
    价格从 150 跌到 147：
        多头持有 3、2、1 三档，空头持有 0 档（刚被上穿平掉）→ 净多头
    价格从 147 涨回 150：
        多头 3、2 档止盈，空头 4 档建仓 → 净敞口开始转空

    这就是双向网格的本质：它不预测方向，只是把「震荡」变成现金流，
    代价是把「趋势」变成负债。

风险提示：双向网格必须用永续合约（现货不能做空），涉及杠杆，风险远高于单向。
本代码仅用于学习与研究，不构成投资建议。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from common import (
    ExchangeClient,
    GridConfig,
    StateStore,
    apply_real_fee,
    build_levels,
    crossed_levels,
    fetch_last_price,
    fmt_money,
    setup_logger,
)


class DualGridBot:
    """双向（多空并行）网格机器人。

    内部维护两套完全独立的状态：
        long_pos  —— 多头持仓，key 为档位索引
        short_pos —— 空头持仓，key 为档位索引
    两者的建仓/平仓条件互为镜像，可以同时存在而不冲突。

    【为什么是「两套独立状态」而不是「一个净持仓」】
        有人会想：多头买 1 张、空头卖 1 张，净持仓为 0，记成 0 不就行了？
        不行。原因有三个：
          1) 两笔单的成交价不同，盈亏必须分开算，否则无法知道到底是哪边在赚钱；
          2) 交易所是分开收手续费的，合并记账会丢掉一半成本；
          3) 真实交易所里多空是两个独立仓位（双向持仓模式），
             分别有各自的强平价，记成净持仓会和账户真实状态对不上，
             一旦断线重连去「对账」就会算错仓位。
        所以宁可多存一份字典，也要保证内存状态和交易所状态一一对应。
    """

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------
    def __init__(self, cfg: Optional[GridConfig] = None):
        self.cfg = cfg or GridConfig()
        # 日志走配置：可写文件、可调级别，与单向策略保持一致，
        # 部署到服务器后用 tail -f logs/dual.log 就能看到全部成交
        self.log = setup_logger(
            "SOL-双向网格",
            level=getattr(logging, self.cfg.log_level.upper(), logging.INFO),
            log_file=self.cfg.resolve_log_file("dual"),
            max_bytes=self.cfg.log_max_bytes,
            backup_count=self.cfg.log_backup_count,
            console=self.cfg.log_console,
        )
        self.ex = ExchangeClient(self.cfg, self.log)
        self.levels: List[float] = build_levels(self.cfg)
        self.store = StateStore(self.cfg.state_file)

        self.prev_price: Optional[float] = None
        # 告警去重：单边行情里「多空合计已达上限」会每个 tick 触发一次，
        # 一天下来几十万行同样的话，真正的成交记录会被彻底淹没
        self._warned: set = set()
        # 内存状态。多空分开记账（long_pos / short_pos），
        # 这样能单独统计「多头贡献多少、空头贡献多少」，而不是只知道一个总数
        self.state: Dict[str, Any] = self._fresh_state()
        self._restore()

        # 双向网格的额外风控参数（单向网格不需要）
        # 净敞口上限：|多头档数 - 空头档数| 超过它就禁止继续朝那个方向加仓。
        # 作用：防止单边趋势里某一方向无限加仓，把账户变成纯赌方向
        self.max_net_levels = max(3, self.cfg.max_open_levels // 2)

    def _fresh_state(self) -> Dict[str, Any]:
        """空仓状态。多头和空头分开记账，方便单独统计两边各自的贡献。

        注意 key 全部用字符串 "3" 而不是整数 3：
        JSON 的 object key 只能是字符串，如果是 int，存盘再读回来会变成 str，
        内存里就会出现 "3" 和 3 两个不同的 key，导致同一档被买两次。
        提前统一成 str 可以彻底避免这个坑。
        """
        return {
            "long_pos": {},        # {"3": {"qty","entry","fee","notional"}}
            "short_pos": {},       # {"4": {"qty","entry","fee","notional"}}
            "long_realized": 0.0,  # 多头已实现净盈亏
            "short_realized": 0.0, # 空头已实现净盈亏
            "fees": 0.0,           # 累计手续费（两边合计）
            "trades": 0,           # 成交笔数
            "stopped": False,
            "stop_reason": "",
        }

    def _restore(self) -> None:
        """从状态文件恢复。和多空仓位相关的一切都要读回来。"""
        saved = self.store.load()
        if not saved:
            return
        for key in self.state:
            if key in saved:
                self.state[key] = saved[key]
        self.log.warning(
            "已从状态文件恢复：多头 %d 档 / 空头 %d 档，已实现 多头%s 空头%s",
            len(self.state["long_pos"]), len(self.state["short_pos"]),
            fmt_money(self.state["long_realized"]),
            fmt_money(self.state["short_realized"]),
        )

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def run(self) -> None:
        """主循环，逻辑与单向版一致：拉价 -> step -> 休眠。"""
        self._print_header()

        while True:
            try:
                price = self.ex.last_price()
            except KeyboardInterrupt:
                self.log.info("收到中断信号，退出。当前状态已落盘。")
                break
            except Exception as exc:
                self.log.error("获取行情异常，%ss 后重试: %s", self.cfg.poll_interval, exc)
                time.sleep(self.cfg.poll_interval)
                continue

            self.step(price)
            time.sleep(self.cfg.poll_interval)

    def step(self, price: float) -> None:
        """处理一个新价格（回测时可直接喂价格序列调用）。"""
        if self.prev_price is None:
            self.prev_price = price
            self.log.info("起始价格 %.4f，网格区间 [%.4f, %.4f]",
                          price, self.levels[0], self.levels[-1])
            self._log_status(price)
            return

        prev, self.prev_price = self.prev_price, price
        self._on_price(prev, price)
        self._log_status(price)

    def _warn_once(self, key: str, msg: str, *args) -> None:
        """同一个 key 只打一次 WARNING，避免单边行情里日志被刷爆。"""
        if key in self._warned:
            return
        self._warned.add(key)
        self.log.warning(msg, *args)

    # ------------------------------------------------------------------
    # 核心：一次价格穿越怎么处理
    # ------------------------------------------------------------------
    def _on_price(self, prev: float, cur: float) -> None:
        """双向网格的核心分发逻辑。

        每个穿越事件会触发两个动作（一个平仓 + 一个反向建仓），
        所以这里必须保证「平仓在开仓之前」吗？其实不需要——
        平多和开空是两笔独立订单，顺序不影响最终持仓。
        但先平后开在保证金不足时更安全（先释放保证金，再占用），
        所以下面统一采用「先平后开」的顺序。
        """
        # 1) 风控优先
        if self._risk_check(cur):
            return

        down_idx, up_idx = crossed_levels(self.levels, prev, cur)
        n = len(self.levels)

        # 2) 先处理所有平仓动作（释放保证金），再处理建仓
        #    上穿 -> 平多头（第 i-1 档）
        #    下穿 -> 平空头（第 i+1 档）
        for i in sorted(up_idx):
            self._close_long(i - 1, cur, reason="多头止盈")
        for i in sorted(down_idx, reverse=True):
            self._close_short(i + 1, cur, reason="空头止盈")

        # 3) 再处理建仓动作
        #    上穿 -> 开空（第 i 档，i >= 1）
        #    下穿 -> 开多（第 i 档，i <= n-2）
        for i in sorted(up_idx):
            self._open_short(i, cur)
        for i in sorted(down_idx, reverse=True):
            self._open_long(i, cur)

    # ------------------------------------------------------------------
    # 多头：建仓 / 平仓
    # ------------------------------------------------------------------
    def _open_long(self, idx: int, price: float) -> None:
        """在第 idx 档建多。第 N-1 档（最高档）不建多，因为上方没有可止盈的档位。

        这里连续做了 5 道检查，任何一道不通过都直接 return。
        写成「层层拦截」而不是「一个大 if」，是因为每一道的拒绝理由不同，
        线上出问题时需要知道到底是哪一道拦下来的。
        """
        # ① 边界：最高档不能建多（上方无档位可卖），负索引直接拒绝
        if idx < 0 or idx > len(self.levels) - 2:
            return
        # ② 该档已经有多单了，不重复建（穿越判定本身幂等，这是双保险）
        if str(idx) in self.state["long_pos"]:
            return
        # ③ 已经触发风控停机，只允许平仓不允许开新仓
        if self.state["stopped"]:
            return

        # ④ 总档数上限：多空合计不能超过配置值，否则保证金会被吃光
        if len(self.state["long_pos"]) + len(self.state["short_pos"]) >= self.cfg.max_open_levels:
            self._warn_once(f"max_l{idx}",
                            "多空合计持仓已达上限 %d，跳过第 %d 档建多",
                            self.cfg.max_open_levels, idx)
            return

        # 净敞口限制：按「这笔开完仓之后」的净敞口来判断，而不是开仓前的。
        # 用开仓前的敞口判断会漏掉一格（开仓前 5 < 6 放行，开完变成 6）。
        net_after = (len(self.state["long_pos"]) + 1) - len(self.state["short_pos"])
        if net_after > self.max_net_levels:
            self._warn_once("net_long",
                            "净多敞口将达 %d 档（上限 %d），跳过第 %d 档建多",
                            net_after, self.max_net_levels, idx)
            return

        # ⑤ 区间外不开仓（跌破下沿说明趋势向下，多头方向应该歇手）
        if self.cfg.block_open_out_of_range and price < self.levels[0]:
            return
        # 五道检查全部通过，才真正下单。买入金额固定为 order_notional，
        # 币数量由「金额 / 当前价」反算，所以价格越低买到的币越多——这就是网格摊低成本的核心
        qty, avg, fee = self.ex.buy(self.cfg.order_notional, price)
        if qty <= 0:
            return

        self.state["long_pos"][str(idx)] = {
            "qty": qty, "entry": avg, "fee": fee, "notional": self.cfg.order_notional,
        }
        self.state["fees"] += fee
        self.state["trades"] += 1
        self.log.info("[建多] 第%2d档 @ %.4f  数量=%.4f  金额=%.2f", idx, avg, qty, avg * qty)
        self.store.save(self.state)

    def _close_long(self, idx: int, price: float, reason: str = "") -> None:
        """平掉第 idx 档多头持仓。净盈亏要扣掉买卖两次手续费。"""
        pos = self.state["long_pos"].get(str(idx))
        if not pos:
            return

        qty, avg, sell_fee = self.ex.sell(pos["qty"], price)
        if qty <= 0:
            return

        net = (avg - pos["entry"]) * qty - sell_fee - pos["fee"]
        self.state["long_realized"] += net
        self.state["fees"] += sell_fee
        self.state["trades"] += 1
        del self.state["long_pos"][str(idx)]

        self.log.info("[平多] 第%2d档 @ %.4f  数量=%.4f  净利=%s  (%s)",
                      idx, avg, qty, fmt_money(net), reason)
        self.store.save(self.state)

    # ------------------------------------------------------------------
    # 空头：建仓 / 平仓
    # 注意方向：开空是 sell，平空是 buy，盈亏公式与多头相反
    # ------------------------------------------------------------------
    def _open_short(self, idx: int, price: float) -> None:
        """在第 idx 档开空。第 0 档（最低档）不开空，因为下方没有可平仓的档位。

        检查顺序与 _open_long 完全镜像，唯一不同的是「区间外」的方向相反：
            建多怕跌破下沿（趋势向下，多头该歇手）
            开空怕涨破上沿（趋势向上，空头该歇手）
        """
        # ① 边界：最低档不能开空（下方无档位可平），越界直接拒绝
        if idx < 1 or idx > len(self.levels) - 1:
            return
        # ② 该档已有空单，不重复开
        if str(idx) in self.state["short_pos"]:
            return
        # ③ 已停机，只平不开
        if self.state["stopped"]:
            return

        # ④ 多空合计档数上限，与建多共用同一个额度
        if len(self.state["long_pos"]) + len(self.state["short_pos"]) >= self.cfg.max_open_levels:
            self._warn_once(f"max_s{idx}",
                            "多空合计持仓已达上限 %d，跳过第 %d 档开空",
                            self.cfg.max_open_levels, idx)
            return

        # 净敞口限制：同样按开仓后的敞口判断，逻辑与建多完全镜像
        net_after = (len(self.state["short_pos"]) + 1) - len(self.state["long_pos"])
        if net_after > self.max_net_levels:
            self._warn_once("net_short",
                            "净空敞口将达 %d 档（上限 %d），跳过第 %d 档开空",
                            net_after, self.max_net_levels, idx)
            return

        # 区间外不开仓（涨破上沿说明趋势向上，空头方向应该歇手）
        if self.cfg.block_open_out_of_range and price > self.levels[-1]:
            return

        qty, avg, fee = self.ex.short(self.cfg.order_notional, price)
        if qty <= 0:
            return

        self.state["short_pos"][str(idx)] = {
            "qty": qty, "entry": avg, "fee": fee, "notional": self.cfg.order_notional,
        }
        self.state["fees"] += fee
        self.state["trades"] += 1
        self.log.info("[开空] 第%2d档 @ %.4f  数量=%.4f  金额=%.2f", idx, avg, qty, avg * qty)
        self.store.save(self.state)

    def _close_short(self, idx: int, price: float, reason: str = "") -> None:
        """平掉第 idx 档空头持仓。

        空头盈亏 = (开空价 - 平仓价) * 数量 - 两次手续费
        注意是「开空价减平仓价」，价格跌了才赚，和多头正好相反。
        """
        pos = self.state["short_pos"].get(str(idx))
        if not pos:
            return

        qty, avg, cover_fee = self.ex.cover(pos["qty"], price)
        if qty <= 0:
            return

        net = (pos["entry"] - avg) * qty - cover_fee - pos["fee"]
        self.state["short_realized"] += net
        self.state["fees"] += cover_fee
        self.state["trades"] += 1
        del self.state["short_pos"][str(idx)]

        self.log.info("[平空] 第%2d档 @ %.4f  数量=%.4f  净利=%s  (%s)",
                      idx, avg, qty, fmt_money(net), reason)
        self.store.save(self.state)

    # ------------------------------------------------------------------
    # 风控
    # ------------------------------------------------------------------
    def _risk_check(self, price: float) -> bool:
        """双向网格的止损：价格跌出下沿或涨出上沿太远，就双边全平。

        双向网格的止损逻辑比单向复杂一点：
            单向只需防「跌太多」，双向要防「跌太多」和「涨太多」——
            涨太多时空头会持续浮亏，虽然多头在赚，但净敞口是空的，
            继续涨下去就是纯亏空头，所以同样要停。

        止损线设计成「区间外再走 stop_loss_pct」：
            上沿 154.54 * 1.15 = 177.7
            下沿 145.54 * 0.85 = 123.7
            只有在区间外还继续走出 15% 才停，避免正常波动被扫。
        """
        if self.state["stopped"]:
            return True

        upper_stop = self.levels[-1] * (1.0 + self.cfg.stop_loss_pct)
        lower_stop = self.levels[0] * (1.0 - self.cfg.stop_loss_pct)
        has_pos = self.state["long_pos"] or self.state["short_pos"]

        if has_pos and (price >= upper_stop or price <= lower_stop):
            self.log.error("价格 %.4f 突破双向止损线 [%.4f, %.4f]，双边全平",
                           price, lower_stop, upper_stop)
            self._close_all(price, "区间止损")
            self.state["stopped"] = True
            self.state["stop_reason"] = f"区间止损 @ {price:.4f}"
            self.store.save(self.state)
            return True

        return False

    def _close_all(self, price: float, reason: str) -> None:
        """双边全平。先平多再平空，顺序无关，但必须用 list() 拷贝 key。"""
        for idx_str in list(self.state["long_pos"].keys()):
            self._close_long(int(idx_str), price, reason=reason)
        for idx_str in list(self.state["short_pos"].keys()):
            self._close_short(int(idx_str), price, reason=reason)

    # ------------------------------------------------------------------
    # 展示
    # ------------------------------------------------------------------
    def _print_header(self) -> None:
        """启动参数 + 档位表 + 双边资金规划。"""
        c = self.cfg
        self.log.info("=" * 78)
        self.log.info("SOL 双向网格（多空并行）  标的=%s  模式=%s",
                      c.symbol, "模拟盘" if c.dry_run else "实盘")
        self.log.info("基准价=%.4f  格宽=%.2f%%  档数=%d  单格金额=%.2fU",
                      c.base_price, c.grid_pct * 100, len(self.levels), c.order_notional)
        self.log.info("多空合计上限=%d 档  净敞口上限=%d 档  杠杆=%dx",
                      c.max_open_levels, self.max_net_levels, c.leverage)
        self.log.info("理论最大名义占用=%.2fU（双边，是单向的 2 倍）",
                      c.order_notional * c.max_open_levels)
        self.log.info("止损区间=[%.4f, %.4f]",
                      self.levels[0] * (1 - c.stop_loss_pct),
                      self.levels[-1] * (1 + c.stop_loss_pct))
        self.log.info("=" * 78)

    def _log_status(self, price: float) -> None:
        """打印多空两边的持仓、浮盈、净敞口。

        为什么不用「合并后的净持仓」来算浮盈：
            多头 3 档 + 空头 3 档，合并成净持仓 0，浮盈永远是 0——
            但实际账户里是两笔手续费 + 两个方向的浮亏浮盈，
            合并计算会把真实风险完全掩盖掉。
            所以这里坚持多空分别算，再相加，账面才和交易所对得上。
        """
        lp, sp = self.state["long_pos"], self.state["short_pos"]

        if not lp and not sp:
            self.log.info("价格 %.4f | 双边空仓 | 已实现 多%s 空%s",
                          price, fmt_money(self.state["long_realized"]),
                          fmt_money(self.state["short_realized"]))
            return

        # 多头浮盈：当前价 - 建仓价
        long_unreal = sum((price - p["entry"]) * p["qty"] for p in lp.values())
        # 空头浮盈：建仓价 - 当前价
        short_unreal = sum((p["entry"] - price) * p["qty"] for p in sp.values())

        total = (self.state["long_realized"] + self.state["short_realized"]
                 + long_unreal + short_unreal)

        self.log.info(
            "价格 %.4f | 多%d档(%s) 空%d档(%s) | 净敞口 %+d 档 | 累计 %s",
            price, len(lp), fmt_money(long_unreal),
            len(sp), fmt_money(short_unreal),
            len(lp) - len(sp), fmt_money(total),
        )


# =============================================================================
# 入口
# =============================================================================
if __name__ == "__main__":
    # 注意：双向网格必须用永续合约（"SOL/USDT:USDT"），现货不能开空。
    # 如果你的账户是双向持仓(hedge mode)，还要把 GridConfig.hedge_mode 置 True，
    # 否则下单会因为 position side 不匹配被交易所拒绝。
    config = GridConfig(
        symbol="SOL/USDT:USDT",   # 必须是永续合约，现货不能开空
        dry_run=True,
        # 0 = 自动取启动时最新价。写死价格（比如早期的 150）会让整片网格
        # 落在当前价之外，策略一直空转不成交，很难看出是参数问题。
        base_price=0.0,
        grid_pct=0.015,           # 双向网格建议格宽略大，因为两边都要付手续费
        grid_count_down=10,
        grid_count_up=10,
        order_notional=50.0,
        max_open_levels=12,       # 多空合计上限
        leverage=3,               # 双向持仓保证金翻倍，杠杆务必压低
        stop_loss_pct=0.15,
        poll_interval=3.0,
        fee_rate_auto=True,       # 启动时按交易所真实 taker 费率判定格宽
        state_file="state_dual.json",
        # 想连币安合约测试网：sandbox=True，并把 EXCHANGE_KEY/SECRET 换成测试网密钥
        # （测试网注册：https://testnet.binancefuture.com）
        sandbox=False,
    )

    # 费率同样按交易所真实值取：双向网格两边都付手续费，
    # 用错费率（现货 0.2% 当成 0.05%）会让「每格赚多少」直接算错 4 倍。
    try:
        print(apply_real_fee(config))
    except ValueError as exc:
        raise SystemExit(f"\n{exc}\n")

    if config.base_price <= 0:
        config.base_price = fetch_last_price(config)

    DualGridBot(config).run()
