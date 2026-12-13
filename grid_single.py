# -*- coding: utf-8 -*-
"""
grid_single.py — SOL 单向网格交易策略（支持做多 / 做空）
================================================================================

【一句话定义】
    只做一个方向：低买高卖（long），或者高卖低买（short），永远不持有反向仓。
    仓位形态是「阶梯式开仓、阶梯式平仓」，本质是一个自动化的均值回归策略。

【做多 vs 做空：镜像关系】

    维度            做多 long                     做空 short
    ----------------------------------------------------------------
    开仓触发        下穿第 i 档（价格跌了）        上穿第 i 档（价格涨了）
    平仓触发        上穿第 i 档 → 平 i-1 档        下穿第 i 档 → 平 i+1 档
    开仓价格区间    第 0 档 ~ 第 N-2 档            第 1 档 ~ 第 N-1 档
    端点留空        最高档不开（上方无处止盈）      最低档不开（下方无处止盈）
    平仓盈亏        (卖价 - 买价) * 数量            (开空价 - 平空价) * 数量
    止损方向        价格跌破下沿再跌 X%            价格涨破上沿再涨 X%
    越界禁开        价格 < 最低档                   价格 > 最高档

    整套规则完全镜像，所以两边共用同一个类，用 cfg.direction 切换。
    写成两个文件、复制两份逻辑是更差的做法：
    任何一处修 bug（比如边界判断）都要记得改两遍，早晚会漏。

【运行原理（以 base=150、格宽 1%、上下各 3 档、做多为例）】

    档位索引   价格       价格跌到这一档时     价格涨到这一档时
    --------------------------------------------------------------
      6       154.54           --              卖掉第 5 档的持仓
      5       153.02           --              卖掉第 4 档的持仓
      4       151.50           --              卖掉第 3 档的持仓
      3       150.00        买入第 3 档          卖掉第 2 档的持仓
      2       148.50        买入第 2 档          卖掉第 1 档的持仓
      1       147.02        买入第 1 档          卖掉第 0 档的持仓
      0       145.54        买入第 0 档            --

    规则就两条：
        下穿第 i 档  ->  买入第 i 档（前提：该档还没持仓、没超过最大档数）
        上穿第 i 档  ->  卖出第 i-1 档的持仓（前提：该档在库里）

    于是每一笔持仓的完整生命周期是：
        在 lower 档买入  ->  在 upper 档（上一档）卖出  ->  赚一格价差
    一格价差 = grid_pct - 2 * fee_rate
    以格宽 1.2%、手续费 0.05% 计：1.2% - 0.1% = 1.1% 的毛利（未计滑点）。

【典型净值曲线形态】
    震荡市：锯齿状稳步向上（每次穿越赚一格）。
    单边上涨：做多很快卖光所有仓位，空仓看着价格继续涨（踏空）；
              做空则不断开空、越亏越多（逆势加仓的典型死法）。
    单边下跌：做多不断买入，仓位越攒越多，浮亏线性扩大（套牢/爆仓）；
              做空反而舒服，一路止盈。

    这就是为什么「同一天同一段行情，做多和做空必须有一个人亏」——
    单向网格赚的是震荡，不是方向。

【启动方式】
    python grid_single.py --direction long     # 做多，模拟盘
    python grid_single.py --direction short -v # 做空，DEBUG 日志
    实盘前请先确认 dry_run，并把 API KEY 放在环境变量里。

风险提示：本代码仅用于学习与研究，不构成投资建议。
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from typing import Any, Dict, List, Optional

from common import (
    ExchangeClient,
    GridConfig,
    StateStore,
    append_trade_journal,
    apply_real_fee,
    build_levels,
    crossed_levels,
    fetch_last_price,
    fmt_money,
    format_summary,
    format_tp_ladder,
    now_str,
    parse_tp_ladder,
    pnl_ratio,
    position_cost,
    position_unrealized,
    position_unrealized_ratio,
    positions_weighted_entry,
    setup_logger,
    summarize,
)
from monitor import BuybackGate, MonitorThread   # 开仓闸门 + 只读监控线程
from storage import MySQLStorage                 # MySQL 落库（可选，未配 DSN 时自动关闭）

# 进程启动时刻。用来区分「上一轮残留的停止标记」和「本轮刚被要求停止」：
# 标记文件的 mtime 早于这个时刻 = 老残留，晚于 = 新请求。
_BOOT_TS: float = time.time()


def _stop_flag_pending(stop_path: str) -> bool:
    """启动阶段检查停止标记（此时主循环还没跑，标志位管不到）。"""
    if not stop_path:
        return False
    try:
        return os.path.getmtime(stop_path) >= _BOOT_TS - 1.0
    except OSError:
        return False


class SingleGridBot:
    """单向网格机器人（direction 决定做多还是做空）。

    一个实例 = 一个交易对 + 一套参数 + 一份状态。
    所有「做决定」的逻辑都在 _on_price / _open_position / _close_position 里，
    下单动作全部委托给 ExchangeClient，账目记录在 self.state 里。

    对外只暴露三个方法：
        step(price)   喂一个价格（回测、单元测试直接调）
        run()         主循环（实盘、模拟盘）
        summary()     当前盈亏摘要（用于临退出时打印）
    """

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------
    def __init__(self, cfg: Optional[GridConfig] = None):
        self.cfg = cfg or GridConfig()
        self.is_long: bool = self.cfg.is_long
        self.direction: str = "long" if self.is_long else "short"

        # 日志名带方向，这样同一台机器同时跑多空两份时，
        # 各自写各自的文件（logs/SOL-单向网格-long.log / -short.log），互不覆盖。
        # run_id 用 启动时刻，方便把一次运行的日志从历史里筛出来。
        # 日志名带「标的+方向+环境」，不再只带方向：
        # 同时跑 SOL 合约和 SOL 现货时，只带方向的旧命名会让两个进程
        # 往同一个 single-long.log 里写，日志互相交错、无法排查。
        self.log = setup_logger(
            f"grid-{self.cfg.instance_slug}",
            level=getattr(logging, self.cfg.log_level.upper(), logging.INFO),
            log_file=self.cfg.resolve_log_file(f"single-{self.cfg.instance_slug}"),
            max_bytes=self.cfg.log_max_bytes,
            backup_count=self.cfg.log_backup_count,
            console=self.cfg.log_console,
            run_id=time.strftime("%m%d-%H%M%S"),
        )

        self.ex = ExchangeClient(self.cfg, self.log)
        self.levels: List[float] = build_levels(self.cfg)
        self.store = StateStore(self.cfg.state_file)

        # 停止标记文件（见 run() 里的检查点）。默认跟状态文件同名 + .stop，
        # 少一个必须记住的参数；回测/纯内存模式没有状态文件，就不启用。
        self.stop_file: str = (
            str(self.cfg.stop_file) if self.cfg.stop_file
            else (str(self.cfg.state_file) + ".stop" if self.cfg.state_file else "")
        )

        # ---- MySQL 落库（可选）----
        # 没配 DSN 时 enabled=False，所有写入都是空操作，行为与旧版本完全一致。
        # 配了但连不上也不会抛：Storage 内部有熔断，交易照常进行。
        self.db = MySQLStorage(
            self.cfg.mysql_dsn if self.cfg.mysql_enabled else "",
            logger=self.log,
        )
        self._db_last_flush = 0.0
        self._db_exit_status = "stopped"
        if self.db.enabled:
            iid = self.db.register(self._db_meta())
            if iid:
                self.db.event(
                    "start",
                    f"启动 {self.cfg.mode_label} {self.cfg.symbol} {self.direction} "
                    f"基准价={self.cfg.base_price:.6g} 格宽={self.cfg.grid_pct * 100:.3f}%",
                )

        # 上次处理的价格。第一次循环时为 None，只用来确定起点，不做穿越判断
        self.prev_price: Optional[float] = None

        # 已打印过的告警 key。价格在档位附近反复抖动时，「已达上限」这类提示
        # 会每几秒刷一次，几千行日志里根本找不到真正的成交记录，所以做去重。
        self._warned: set = set()

        # 开仓闸门：监控「开仓与平仓的平衡度」，失衡时暂缓开仓（详见 monitor.py）
        # 注意它是有状态的（带滞回），必须在主循环里同步调用，不能丢进线程
        self.gate = BuybackGate(
            open_trigger=self.cfg.monitor_buy_trigger,
            min_close_ratio=self.cfg.monitor_min_sell_ratio,
            resume_ratio=self.cfg.monitor_resume_ratio,
            enabled=self.cfg.monitor_enabled,
        )

        # 给监控线程读的「快照」。主循环每个 tick 整体覆盖一次，
        # 线程只会读到完整的上一帧，读写之间不需要任何锁。
        self._snap: Dict[str, Any] = self._empty_snapshot()

        self._monitor: Optional[MonitorThread] = None

        # ---- 运行期统计（不落盘，重启后重新计数；落盘的是 state 里的累计值）----
        self.tick: int = 0                 # 已处理的 tick 数
        self.started_at: float = time.time()
        self.peak_equity: float = 0.0      # 净值峰值，用于算最大回撤
        self.max_drawdown: float = 0.0     # 最大回撤（绝对值，USDT）
        self.max_drawdown_pct: float = 0.0 # 最大回撤（相对峰值净值的百分比）
        self.wins: int = 0                 # 盈利平仓次数
        self.losses: int = 0               # 亏损平仓次数
        self.gross_profit: float = 0.0     # 所有盈利平仓的净额之和
        self.gross_loss: float = 0.0       # 所有亏损平仓的净额之和（负数）
        self._stop_requested: bool = False # 收到 SIGTERM/SIGINT 后置 True，主循环优雅退出
        # 收到 SIGUSR1 后置 True：下一个 tick 平掉全部持仓，但**不停机**。
        # 和 _stop_requested 分开，是因为「平仓」和「关机」是两件完全不同的事：
        # 用户点「一键平仓」通常是想落袋后继续跑，不是想关掉机器人。
        self._flatten_requested: bool = False

        # 逐笔成交明细。回测结束后用它算胜率、平均单格利润、画资金曲线。
        # 实盘也保留（内存里几千条，可以忽略），方便出问题时直接 dump 出来对账。
        self.trade_log: List[Dict[str, Any]] = []

        # 内存状态，结构见 _fresh_state()
        self.state: Dict[str, Any] = self._fresh_state()
        self._restore()  # 如果存在状态文件，把上次的持仓读回来

    def _fresh_state(self) -> Dict[str, Any]:
        """返回一份全新的空仓状态。

        positions 的 key 是「档位索引的字符串形式」：
            用字符串而不是 int，是因为 JSON 的 key 只能是字符串，
            存盘再读回来时 int 会变成 str，提前统一可以少踩一个坑。
        """
        return {
            "positions": {},      # {"3": {"qty": 0.33, "entry": 150.1, "fee": 0.02, "notional": 50, "tick": 12}}
            "realized_pnl": 0.0,  # 已实现净盈亏（已扣开仓和平仓两次手续费）
            "fees": 0.0,          # 累计手续费，便于最后核算成本
            "trades": 0,          # 成交笔数（开仓+平仓都算）
            # 分段止盈实际平掉的档数。单独计数，是因为「止盈开了但一次没触发」
            # 和「止盈触发了但没赚钱」在盈亏上完全一样（都是没效果），
            # 但原因和改法天差地别：前者是触发线够不到，后者是触发时机不对。
            "tp_closes": 0,
            # 下面两个计数器是开仓闸门的输入，必须一起存盘：
            # 如果重启后归零，闸门会以为「刚开机什么都没开」，直接失去保护能力
            "open_count": 0,      # 累计开仓格数，只增不减
            "close_count": 0,     # 累计平仓格数，只增不减
            # 历史最大同时持仓档数。这是评估「风险敞口」最直接的指标，
            # 回测时用它对比「加不加闸门」到底把最坏情况压小了多少
            "peak_levels": 0,
            "stopped": False,     # 是否已触发风控停机（停机后不再开新仓）
            "stop_reason": "",    # 停机原因，用于日志复盘
            # 已触发的分段止盈阶梯下标。必须落盘：
            # 否则重启后浮盈还在触发线之上，会把同一级又平一遍。
            "tp_done": [],
            # step 口径的两个游标：锚点（本轮最低开仓价）和已触发的批号。
            # 同样必须落盘，否则重启会把已经减过的批次按同样价格再减一次。
            "tp_anchor": 0.0,
            "tp_step": 0,
        }

    def _empty_snapshot(self) -> Dict[str, Any]:
        """初始快照。价格用基准价，避免监控线程在第一次 step 之前打出 0.0000。"""
        return {
            "price": self.cfg.base_price, "paused": False,
            "direction": self.direction,
            "open_count": 0, "close_count": 0,
            "close_ratio": 1.0, "in_flight": 0, "open_levels": 0,
            "unrealized": 0.0, "realized": 0.0,
        }

    def _restore(self) -> None:
        """从状态文件恢复。恢复后要做一次一致性提醒，不要静默续跑。"""
        saved = self.store.load()
        if not saved:
            return
        # 只覆盖我们认识的字段，防止旧版本状态文件多出来的字段污染内存结构
        for key in self.state:
            if key in saved:
                self.state[key] = saved[key]
        self.log.warning(
            "已从状态文件恢复：持仓 %d 档，已实现盈亏 %s，开机次数 %d/%d，停机标记=%s",
            len(self.state["positions"]),
            fmt_money(self.state["realized_pnl"]),
            self.state["open_count"], self.state["close_count"],
            self.state["stopped"],
        )

    # ------------------------------------------------------------------
    # MySQL 落库（可选）
    # ------------------------------------------------------------------
    def _db_meta(self) -> Dict[str, Any]:
        """构造实例注册信息。只在启动时调一次。"""
        return {
            "instance_key": self.cfg.instance_key or self.cfg.default_instance_key,
            "symbol": self.cfg.symbol,
            "base_asset": self.cfg.base_asset,
            "market": self.cfg.market_type,
            "direction": self.direction,
            "exchange": self.cfg.exchange,
            "env": self.cfg.env_kind,
            "dry_run": self.cfg.dry_run,
            "mode_label": self.cfg.mode_label,
            "pid": os.getpid(),
            "base_price": self.cfg.base_price,
            "grid_pct": self.cfg.grid_pct,
            "order_notional": self.cfg.order_notional,
            "max_levels": self.cfg.max_open_levels,
            "leverage": self.cfg.leverage if self.cfg.market_type == "swap" else 1,
            "tp_mode": self.cfg.tp_mode,
            "tp_ladder": format_tp_ladder(self.cfg.tp_ladder),
            "config": {
                "symbol": self.cfg.symbol,
                "market": self.cfg.market_type,
                "direction": self.direction,
                "exchange": self.cfg.exchange,
                "sandbox": self.cfg.sandbox,
                "dry_run": self.cfg.dry_run,
                "base_price": self.cfg.base_price,
                "grid_pct": self.cfg.grid_pct,
                "grid_up": self.cfg.grid_count_up,
                "grid_down": self.cfg.grid_count_down,
                "notional": self.cfg.order_notional,
                "max_levels": self.cfg.max_open_levels,
                "leverage": self.cfg.leverage,
                "stop_loss_pct": self.cfg.stop_loss_pct,
                "tp_mode": self.cfg.tp_mode,
                "tp_ladder": format_tp_ladder(self.cfg.tp_ladder),
                "poll_interval": self.cfg.poll_interval,
                "fee_rate": self.cfg.fee_rate,
            },
        }

    def _db_snap(self, price: float) -> Dict[str, Any]:
        """把内存状态整理成 sg_state 的一行。"""
        positions = self.state["positions"]
        unrealized = position_unrealized(positions, price, self.is_long)
        realized = float(self.state["realized_pnl"])
        return {
            "price": price,
            "open_levels": len(positions),
            "peak_levels": int(self.state.get("peak_levels") or 0),
            "open_count": int(self.state.get("open_count") or 0),
            "close_count": int(self.state.get("close_count") or 0),
            "realized_pnl": realized,
            "unrealized_pnl": unrealized,
            "net_pnl": realized + unrealized,
            "fees": float(self.state["fees"]),
            "position_cost": position_cost(positions),
            "tp_closes": int(self.state.get("tp_closes") or 0),
            "drawdown_pct": round(self.max_drawdown_pct * 100, 4),
            "tick": int(self.tick),
            "stopped": 1 if self.state["stopped"] else 0,
            "stop_reason": str(self.state.get("stop_reason") or "")[:128],
        }

    def _db_flush(self, price: float, equity: bool = False, force: bool = True) -> None:
        """把状态 + 持仓写进 MySQL。

        为什么默认 force=True 却还要节流：
            _close_all 一次平 60 档，每档都会调到这里。逐档各写一次
            等于 60 次往返，既慢又把数据库打满；节流到 0.5 秒一次，
            平仓结束后再 force 一次收尾，数据一样准确。
        """
        if not self.db.enabled or not self.db.instance_id:
            return
        now = time.time()
        if not force and now - self._db_last_flush < 0.5:
            return
        self._db_last_flush = now
        snap = self._db_snap(price)
        self.db.save_state(snap)
        self.db.save_positions(self.state["positions"])
        if equity:
            self.db.add_equity(snap)

    def _db_close(self) -> None:
        """退出时收尾：标记状态、写一条停止事件、关连接。"""
        if not self.db.enabled:
            return
        reason = str(self.state.get("stop_reason") or "")
        if not reason and self._db_exit_status == "stopped":
            reason = f"正常停止（tick={self.tick}）"
        try:
            self.db.finish(self._db_exit_status, reason)
        finally:
            self.db.close()

    # ------------------------------------------------------------------
    # 主循环（实盘 / 模拟盘）
    # ------------------------------------------------------------------
    def _install_signal_handlers(self) -> None:
        """接管 SIGINT / SIGTERM，让进程能「优雅退出」。

        为什么必须处理 SIGTERM：
            部署到 Ubuntu 后是 systemd 托管的。`systemctl stop sol-grid` 发的是
            SIGTERM，默认行为是「立刻杀死进程」——正在执行的 _open_position 可能
            只写了一半状态文件就被打断。虽然 StateStore 用了原子替换不会写坏文件，
            但「已经下单、还没记账」的那笔成交会丢，重启后账目对不上。
            接管之后，我们先把状态落盘、打印汇总、结束监控线程，再退出。

        Windows 没有 SIGTERM 的语义，但有 SIGBREAK：管理器用
        CREATE_NEW_PROCESS_GROUP 拉起子进程后发 CTRL_BREAK_EVENT，
        子进程就会收到 SIGBREAK。不接管它的话，Windows 上「停止」
        只能硬杀，最后一条状态和汇总都会丢。
        """
        def _handler(signum, _frame):
            name = signal.Signals(signum).name
            self.log.warning("收到 %s 信号，准备优雅退出（本轮处理完后停止）", name)
            self._stop_requested = True

        for sig_name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):
                # 非主线程调用 signal.signal 会抛 ValueError，SIGHUP 在 Windows 不存在
                pass

        # SIGUSR1 = 「一键平仓」：平掉全部持仓，但机器人继续运行。
        # 为什么用信号而不是让控制台直接改状态文件：
        #   状态文件归交易进程所有，两个进程同时写必然互相覆盖（原子替换只能
        #   保证文件不写坏，不能保证两次修改都不丢）。信号只传递「意图」，
        #   真正的成交仍由持有仓位的那一方执行，账目和交易所才可能一致。
        def _flatten_handler(signum, _frame):
            self.log.warning("收到 SIGUSR1：将在下一个 tick 平掉全部持仓（不停机）")
            self._flatten_requested = True

        usr1 = getattr(signal, "SIGUSR1", None)
        if usr1 is not None:
            try:
                signal.signal(usr1, _flatten_handler)
            except (ValueError, OSError):
                # Windows 没有 SIGUSR1；控制台在那种环境下会退回「停机器人再平仓」
                pass

    def _stop_flag_path(self) -> str:
        return getattr(self, "stop_file", "") or ""

    def _clear_stop_flag(self) -> None:
        """收尾时删掉停止标记（正常退出路径调用）。"""
        path = self._stop_flag_path()
        if not path:
            return
        try:
            os.remove(path)
        except OSError:
            pass

    def _prune_stale_stop_flag(self) -> None:
        """启动时清掉「上一轮留下的」标记。

        判定依据是 mtime 早于本进程启动时间：
            - 上次运行残留的标记一定早于本进程 → 删掉，否则新进程一起来就自杀，
              表现为「启动即停止」，日志上还什么都看不出来，最难查；
            - 「刚启动就被要求停止」（外部在进程起来之后才写的）晚于启动时间
              → 保留，照样生效。
        所以这里不能无条件删除，否则和「启动后立刻点停止」互相打架。
        """
        path = self._stop_flag_path()
        if not path:
            return
        # 判定用「进程启动时刻」_BOOT_TS，不能用 self.started_at：
        # started_at 是 Bot 构造时才赋的，而拉费率/拉行情那十几秒里外部
        # 完全可能已经点了停止——那段时间写下的标记是「新请求」，
        # 用 started_at 判会被误当成残留删掉，表现就是「点了停止没反应」。
        try:
            if os.path.getmtime(path) < _BOOT_TS - 1.0:
                os.remove(path)
        except OSError:
            pass

    def _stop_by_flag(self) -> bool:
        """外部写了停止标记文件 -> 返回 True，由调用方优雅退出。"""
        path = self._stop_flag_path()
        if not path:
            return False
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return False
        if mtime < _BOOT_TS - 1.0:
            # 上一轮残留的老标记：忽略并清掉，免得每个 tick 都命中
            try:
                os.remove(path)
            except OSError:
                pass
            return False
        self.log.warning("[停止] 收到停止标记文件 %s，本轮处理完后退出", path)
        return True

    def run(self) -> None:
        """主循环：拉价格 -> 处理 -> 睡觉。Ctrl+C / SIGTERM 可安全退出。"""
        self._print_header()
        self._install_signal_handlers()
        self._prune_stale_stop_flag()

        # 启动只读监控线程。它只打印健康度、只在「放行<->暂停」翻转时推告警，
        # 不参与任何交易决策（决策在 _open_position 里同步做），所以线程死了也不影响策略。
        if self.cfg.monitor_thread:
            self._monitor = MonitorThread(
                snapshot_fn=lambda: self._snap,
                interval=self.cfg.monitor_interval,
                logger=self.log,     # 监控面板也写进日志文件，便于事后回看
                name=f"monitor-{self.direction}",
            )
            self._monitor.start()
            self.log.info("[监控] 只读监控线程已启动，间隔 %.0fs", self.cfg.monitor_interval)

        quote_fail = 0   # 连续行情失败次数，用于降噪和自愈判断

        try:
            while not self._stop_requested:
                if self._stop_by_flag():
                    # 记下原因：落库/页面都要能看出「是人点的停止」还是「自己崩了」。
                    self.state["stop_reason"] = "收到停止标记文件"
                    self._stop_requested = True
                    break
                try:
                    price = self.ex.last_price()
                    if quote_fail:
                        # 恢复时打一条，否则「失败了 20 次」这件事在日志里没有终点
                        self.log.info("[行情] 行情源已恢复（此前连续失败 %d 次）", quote_fail)
                        quote_fail = 0
                except KeyboardInterrupt:
                    raise
                except Exception as exc:  # 行情层异常不应该杀死进程
                    quote_fail += 1
                    # 前 3 次每次都打，之后每 20 次打一次，避免断网时把日志写满
                    if quote_fail <= 3 or quote_fail % 20 == 0:
                        self.log.error("[行情] 获取失败（连续 %d 次），%ss 后重试: %s",
                                       quote_fail, self.cfg.poll_interval, exc)
                    time.sleep(self.cfg.poll_interval)
                    continue

                self.step(price)            # 核心逻辑
                time.sleep(self.cfg.poll_interval)
        except KeyboardInterrupt:
            self.log.warning("[退出] 收到 Ctrl+C")
        except Exception:
            # 标记成 error 再往上抛：finally 里要按真实原因写库，
            # 否则崩溃退出会被记成「正常停止」，看板看不出区别。
            self._db_exit_status = "error"
            raise
        finally:
            # 无论怎么退出，都要通知监控线程收尾，避免退出时线程还在打日志
            if self._monitor is not None:
                self._monitor.stop()
                self._monitor = None
            # 最后再落一次盘，并打印本次运行的汇总
            self.store.save(self.state)
            self._print_session_summary()
            self._db_flush(self.prev_price or self.cfg.base_price, equity=True, force=True)
            self._db_close()
            # 收尾时把标记删掉：留着的话下次启动要依赖 _clear_stop_flag 兜底，
            # 万一那个文件被别人读到，还会误判这进程「还在等停止」。
            self._clear_stop_flag()

    def step(self, price: float) -> None:
        """处理「一个新价格」。

        单独抽成方法的原因：回测和单元测试可以直接喂价格序列，
        不必真的联网、也不必等 poll_interval。
        回测器就是靠循环调用它跑完几万根 K 线的。
        """
        # 价格必须是正数。交易所偶尔会返回 0（限频、维护、接口异常），
        # 一旦让 0 进入计算，后面所有除法和收益率都会变成 inf/nan，账目彻底废掉。
        if price is None or price <= 0:
            self._warn_once("bad_price", "收到非法价格 %r，本 tick 跳过", price)
            return

        # 第一轮只记录起点，不做穿越判断（否则会从 None 开始比较，无意义）
        if self.prev_price is None:
            self.prev_price = price
            self.log.info("[启动] 起始价格 %.4f，网格区间 [%.4f, %.4f]",
                          price, self.levels[0], self.levels[-1])
            self._log_status(price, force=True)
            self._publish_snapshot(price)
            return

        # 一次元组赋值同时完成「读旧值」和「写新值」，比先读再写少一行、
        # 也避免中途被别的逻辑改掉 self.prev_price（虽然单线程下不会，但习惯一致）
        prev, self.prev_price = self.prev_price, price
        self.tick += 1

        # 核心逻辑。注意它内部可能「在同一个 tick 里连续开/平多档」——
        # 价格一次性跳过 3 个档位时，会补 3 笔成交，而不是只成交 1 笔。
        # 这也是回测里成交次数比「肉眼看着的穿越次数」多的原因。
        self._on_price(prev, price)
        self._log_status(price)
        self._publish_snapshot(price)

        # 定期落盘 + 心跳。成交量稀疏的行情里，可能几个小时都没有一笔成交，
        # 这时如果只靠「成交才落盘」，状态文件里的最新价会一直是几小时前的。
        #
        # 为什么心跳和落盘用同一个周期（snapshot_every）而不是各配一个：
        #   两者都是「定时维护动作」，分开配只会让人多记一个参数，
        #   而多出来的灵活性没有实际使用场景。合并后一个数字就能同时调松紧。
        #
        # 注意这里用的是 self.tick % N，而不是按墙钟时间。
        #   回测时 tick 走得飞快，按时间会几乎不触发；实盘 tick 间隔固定，
        #   两者等价。用 tick 计数能让回测和实盘的日志节奏保持一致，便于对照。
        if self.cfg.snapshot_every > 0 and self.tick % self.cfg.snapshot_every == 0:
            self.store.save(self.state)
            self._log_heartbeat(price)

        # ---- MySQL 心跳 ----
        # 快照周期（默认 60 tick ≈ 3 分钟）太久，页面上分不清「没成交」和
        # 「进程死了」。这里用更快的节奏：每 10 tick 刷一次心跳 + 状态，
        # 每个快照周期额外插一条净值曲线点。
        if self.db.enabled:
            if self.cfg.snapshot_every > 0 and self.tick % self.cfg.snapshot_every == 0:
                self._db_flush(price, equity=True)
            elif self.tick % 10 == 0:
                self._db_flush(price, force=True)

    # ------------------------------------------------------------------
    # 快照（给监控线程读）
    # ------------------------------------------------------------------
    def _publish_snapshot(self, price: float) -> None:
        """把当前状态整理成一份快照，整体替换 self._snap。

        为什么用「整体替换」而不是「逐个字段更新」：
            逐个更新的话，监控线程可能读到「价格已经更新、持仓还没更新」的中间态。
            整体替换是一次引用赋值，在 CPython 里是原子操作，线程读到的
            要么是上一帧的完整快照，要么是这一帧的完整快照，绝不会有半成品。
        """
        positions = self.state["positions"]
        unrealized = position_unrealized(positions, price, self.is_long)

        # 这里只读 gate 的状态，不做任何判定，保证快照函数是纯只读的。
        # 闸门状态机由 _on_price 每个 tick 推进一次，所以这里读到的永远是最新值。
        open_count = self.state["open_count"]
        close_count = self.state["close_count"]
        ratio = close_count / open_count if open_count else 1.0

        self._snap = {
            "price": price,
            "direction": self.direction,
            "paused": self.gate.paused,
            "open_count": open_count,
            "close_count": close_count,
            "close_ratio": ratio,
            "in_flight": open_count - close_count,
            "open_levels": len(positions),
            "unrealized": unrealized,
            "realized": self.state["realized_pnl"],
        }

    def _warn_once(self, key: str, msg: str, *args) -> None:
        """同一个 key 只打一次 WARNING，避免日志被高频重复信息淹没。

        价格在每个档位附近来回抖时，「已达上限」「跌破下沿」这类提示
        可能每秒都触发一次。不去重的话，一天下来日志几百兆全是同一句话。
        """
        if key in self._warned:
            return
        self._warned.add(key)
        self.log.warning(msg, *args)

    # ------------------------------------------------------------------
    # 核心：一次价格变动怎么处理
    # ------------------------------------------------------------------
    def _on_price(self, prev: float, cur: float) -> None:
        """一次价格穿越的完整处理流程。

        顺序很重要：
            1) 先风控（止损/止盈），任何时候风控优先
            2) 再推进闸门状态机
            3) 最后处理穿越（开仓 / 平仓）

        为什么闸门每 tick 都要 evaluate：
            只有下穿（做多）才会触发开仓，如果价格一路上涨，_open_position
            根本不会被调用，闸门就会一直卡在「暂停」状态无法恢复。
            每 tick 推进一次，状态永远是准的，监控面板也不会失真。
        """
        # 1) 风控。返回 True 表示本 tick 已被风控接管，不再执行网格逻辑
        if self._risk_check(cur):
            return

        # 1.5) 一键平仓（控制台按钮 -> SIGUSR1）。平完跳过本 tick，
        #      避免「刚平完又立刻按网格开仓」，让人看不出平仓到底生效没有。
        if self._check_flatten(cur):
            return

        # 1.6) 分段止盈。放在网格穿越之前，是因为它的语义是「落袋」，
        #      和「价格穿越档位」无关：浮盈够厚就该减，不需要等某一格被穿过。
        self._check_take_profit(cur)

        # 2) 推进闸门状态机（有副作用，不能省）
        self.gate.evaluate(self.state["open_count"], self.state["close_count"])

        down_idx, up_idx = crossed_levels(self.levels, prev, cur)

        # level 口径要接管「涨一格卖一格」：那一套平的是相邻格（一格只赚一个格宽），
        # 而 level 口径希望每档赚到自己的目标收益率才走。两套同时开，目标收益率
        # 只要大于格宽就永远轮不到它触发——所以这里必须二选一，而不是叠加。
        grid_close = self.cfg.tp_mode != "level"

        # 这里用 is_long 分支而不是「把做空写成负数方向」：
        #   符号技巧能少写几行，但可读性会崩，事后排查时根本看不出哪边是开哪边是平。
        #   两个分支各 6 行，写清楚比写短重要。
        if self.is_long:
            # ---- 做多：下穿买入，上穿卖出上一档 ----
            # 下穿从高档位往低档位处理，保证批量成交时先买贵的、后买便宜的，
            # 更符合「越跌越买」的语义，日志从上往下读也顺。
            for idx in sorted(down_idx, reverse=True):
                self._open_position(idx, cur)
            # 上穿第 idx 档 = 第 idx-1 档的持仓到了止盈价
            if grid_close:
                for idx in sorted(up_idx):
                    self._close_position(idx - 1, cur, reason="网格止盈")
        else:
            # ---- 做空：上穿开空，下穿平掉下一档 ----
            # 上穿从低档位往高档位处理：价格是往上走的，先触碰低档
            for idx in sorted(up_idx):
                self._open_position(idx, cur)
            # 下穿第 idx 档 = 第 idx+1 档的空单到了止盈价
            # 价格往下走，先触碰高档位，所以 reverse=True
            if grid_close:
                for idx in sorted(down_idx, reverse=True):
                    self._close_position(idx + 1, cur, reason="网格止盈")

    # ------------------------------------------------------------------
    # 成交账本
    # ------------------------------------------------------------------
    def _journal(self, action: str, idx: int, price: float, qty: float, fee: float,
                 pnl: float = 0.0, entry: Optional[float] = None,
                 reason: str = "") -> None:
        """把一笔成交写进 JSONL 账本，供网页看板展示。

        为什么不直接让看板解析日志：
            日志是给人看的，格式随手会改（加个字段、调个空格），
            解析一旦失配就是静默空表；JSONL 是给程序看的契约，字段名固定。
        为什么不用 state 文件：平仓后那条持仓记录就删了，历史不可追。
        """
        path = self.cfg.resolve_journal_file()
        if not path:
            return
        rec: Dict[str, Any] = {
            # ts 用本地时间给人和看板显示，epoch 给程序排序/算持有时长，
            # 两个都写是为了避免看板里出现「时区差 8 小时」这种对不上的账
            "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "epoch": round(time.time(), 3),
            "action": action,               # open / close
            "direction": self.direction,    # long / short
            "level": idx,                   # 档位索引
            "price": round(price, 6),       # 实际成交均价
            "qty": round(qty, 8),
            "fee": round(fee, 6),
            "pnl": round(pnl, 6),           # 只有平仓才有意义
            "entry": None if entry is None else round(entry, 6),
            "reason": reason,
            "symbol": self.cfg.symbol,
            # 落库时直接用「现货/合约」，不再从 symbol 里现猜：
            # 报表要按市场维度聚合，多存一列比每个查询都写一遍 IF 简单得多
            "market": self.cfg.market_type,
            "mode": self.cfg.mode_label,
        }
        append_trade_journal(path, rec)

        # 同一个 rec 直接落 MySQL，字段含义与 JSONL 完全一致，
        # 保证「本地账本」和「数据库」对得上，不会出现两套口径。
        if getattr(self, "db", None) is not None and self.db.enabled:
            self.db.add_trade(rec)

    # ------------------------------------------------------------------
    # 开仓
    # ------------------------------------------------------------------
    def _open_position(self, idx: int, price: float) -> None:
        """在第 idx 档开一份仓（做多买入 / 做空卖出）。

        有六种情况会跳过，每一种都必须在日志里说清楚原因，
        否则线上排查时完全不知道「为什么这里没开」。
        """
        n = len(self.levels)

        # ① 档位合法性：端点那一档不开，因为对面没有可用于平仓的档位
        #    做多：最高档(索引 n-1)上方无档，开了无处止盈
        #    做空：最低档(索引 0)下方无档，开了无处止盈
        if self.is_long:
            if idx < 0 or idx > n - 2:
                return
        else:
            if idx < 1 or idx > n - 1:
                return

        # ② 该档已经有仓了，不重复开（穿越判断本身幂等，这里是双保险）
        if str(idx) in self.state["positions"]:
            return

        # ③ 已达最大持仓档数。这是最重要的安全阀，防止单边行情无限加仓
        if len(self.state["positions"]) >= self.cfg.max_open_levels:
            self._warn_once(f"max_{idx}",
                            "[风控] 已达最大持仓档数 %d，跳过第 %d 档开仓",
                            self.cfg.max_open_levels, idx)
            return

        # ④ 价格已经跑出网格区间，且开启了「区间外不开仓」
        if self.cfg.block_open_out_of_range:
            if self.is_long and price < self.levels[0]:
                self._warn_once("below_range",
                                "[风控] 价格 %.4f 已跌破网格下沿 %.4f，暂停开多",
                                price, self.levels[0])
                return
            if (not self.is_long) and price > self.levels[-1]:
                self._warn_once("above_range",
                                "[风控] 价格 %.4f 已涨破网格上沿 %.4f，暂停开空",
                                price, self.levels[-1])
                return

        # ⑤ 已经触发过风控停机，只允许平仓，不允许再开
        if self.state["stopped"]:
            return

        # ⑥ 持仓健康度闸门：开得多、平得少，说明在单边行情里不停逆势加仓，暂缓
        #    注意 evaluate() 每次调用都会更新内部状态机，所以必须「无条件调用」，
        #    不能写成 if xxx and self.gate.paused —— 那样会漏掉状态迁移。
        gate = self.gate.evaluate(self.state["open_count"], self.state["close_count"])
        if not gate.allow_open:
            self._warn_once("gate_paused", "[闸门] 暂缓开仓：%s", gate.reason)
            return
        # 闸门放行时清掉旧的暂停告警，这样下次再暂停还能重新提醒一次
        self._warned.discard("gate_paused")

        # 执行开仓。做多用 buy，做空用 short。
        side_label = "买入开多" if self.is_long else "卖出开空"
        if self.is_long:
            qty, avg, fee = self.ex.buy(self.cfg.order_notional, price)
        else:
            qty, avg, fee = self.ex.short(self.cfg.order_notional, price)
        if qty <= 0:
            self.log.error("[开仓] 第%d档 成交数量为 0，已跳过（检查单格金额是否过低）", idx)
            return

        # 记账：entry 用实际成交均价而不是档位价，滑点才算得准
        self.state["positions"][str(idx)] = {
            "qty": qty,
            "entry": avg,
            "fee": fee,
            "notional": self.cfg.order_notional,
            "tick": self.tick,           # 开仓时的 tick，用于算持有时长
        }
        self.state["fees"] += fee
        self.state["trades"] += 1
        # 闸门输入：累计开仓格数。注意做空时这里也是「开仓」，
        # 底层成交是卖单，但语义是开仓——所以计数器叫 open_count 而不是 buy_count
        self.state["open_count"] += 1
        # 刷新历史最大持仓档数（风险敞口峰值）
        self.state["peak_levels"] = max(self.state["peak_levels"],
                                        len(self.state["positions"]))

        self.log.info(
            "[开仓] %s 第%2d档 @ %.4f  档位价=%.4f  数量=%.4f  金额=%.2fU  手续费=%.4f  "
            "现持仓=%d档",
            side_label, idx, avg, self.levels[idx], qty, avg * qty, fee,
            len(self.state["positions"]),
        )

        self.trade_log.append({
            "tick": self.tick, "action": "open", "side": self.direction,
            "level": idx, "price": avg, "qty": qty, "fee": fee, "pnl": 0.0,
        })

        self.store.save(self.state)  # 每笔成交立刻落盘，防崩溃丢状态
        # 账本也立刻落：先 save 状态再记账本，顺序上宁可账本少一行，
        # 也不能出现「账本有、状态没有」——那样重启后会拿状态为准，
        # 看板却显示有一笔不存在的持仓，对账永远差一格。
        self._journal("open", idx, avg, qty, fee)
        self._db_flush(avg, force=False)

    # ------------------------------------------------------------------
    # 平仓
    # ------------------------------------------------------------------
    def _close_position(self, idx: int, price: float, reason: str = "") -> None:
        """平掉第 idx 档的持仓（做多卖出 / 做空买入回补）。

        净盈亏 = 方向价差 * 数量 - 开仓手续费 - 平仓手续费
        注意是「净」盈亏，很多网格回测把手续费漏掉，结果实盘一跑就亏。
        """
        pos = self.state["positions"].get(str(idx))
        if not pos:
            return  # 该档本来就没仓，正常情况（比如刚启动时上方档位是空的）

        side_label = "卖出平多" if self.is_long else "买入平空"
        if self.is_long:
            qty, avg, close_fee = self.ex.sell(pos["qty"], price)
        else:
            qty, avg, close_fee = self.ex.cover(pos["qty"], price)
        if qty <= 0:
            self.log.error("[平仓] 第%d档 成交数量为 0，已跳过", idx)
            return

        # 毛利润：做多看涨、做空看跌，符号在这里统一处理
        if self.is_long:
            gross = (avg - pos["entry"]) * qty
        else:
            gross = (pos["entry"] - avg) * qty
        net = gross - close_fee - pos["fee"]

        self.state["realized_pnl"] += net
        self.state["fees"] += close_fee
        self.state["trades"] += 1
        # 闸门输入：累计平仓格数。注意止损全平也算平仓——
        # 口径统一为「所有平仓都算」，否则止损后闸门会以为库存没释放而错误锁死。
        self.state["close_count"] += 1
        del self.state["positions"][str(idx)]  # 清空该档，允许下次穿越重新开仓

        # 胜率与盈亏比统计。用净额判定胜负，不用毛额：
        # 一格利润可能只有 0.3U，手续费 0.1U，毛赚但净亏的情况非常普遍。
        if net >= 0:
            self.wins += 1
            self.gross_profit += net
            self._warned.discard("loss_streak")   # 出现盈利，重置连续亏损提醒
        else:
            self.losses += 1
            self.gross_loss += net

        hold_ticks = max(0, self.tick - int(pos.get("tick", self.tick)))
        self.log.info(
            "[平仓] %s 第%2d档 @ %.4f  开仓价=%.4f  数量=%.4f  毛利=%s  净利=%s  "
            "持有时长=%d tick  (%s)",
            side_label, idx, avg, pos["entry"], qty,
            fmt_money(gross), fmt_money(net), hold_ticks, reason,
        )

        self.trade_log.append({
            "tick": self.tick, "action": "close", "side": self.direction,
            "level": idx, "price": avg, "qty": qty, "fee": close_fee, "pnl": net,
        })

        # 平仓这类记录必须带 entry：看板要成对显示「买在哪、卖在哪」，
        # 只给卖价的话，用户没法判断这格到底是赚了还是亏了（尤其做空时方向是反的）。
        self._journal("close", idx, avg, qty, close_fee, pnl=net,
                      entry=float(pos["entry"]), reason=reason)
        self._db_flush(avg, force=False)

        # 整体止盈：达到目标收益率就全平停机（长跑模式可以不启用）
        if self.cfg.take_profit_ratio > 0:
            cap = self.cfg.max_capital
            if pnl_ratio(self.state["realized_pnl"], cap) >= self.cfg.take_profit_ratio:
                self.log.info("[风控] 触发整体止盈（净收益率 %.2f%%），全部平仓并停机",
                              pnl_ratio(self.state["realized_pnl"], cap) * 100)
                self._close_all(price, "整体止盈")
                self.state["stopped"] = True
                self.state["stop_reason"] = f"整体止盈 @ {price:.4f}"

        self.store.save(self.state)

    # ------------------------------------------------------------------
    # 风控
    # ------------------------------------------------------------------
    def _risk_check(self, price: float) -> bool:
        """价格止损检查。返回 True 表示已触发停机。

        做多：止损线 = 最低档 * (1 - stop_loss_pct)
              举例：最低档 145.54、止损 15% -> 123.71。
              跌到这里说明「跌破网格 + 继续跌 15%」，趋势已经完全走坏。
        做空：止损线 = 最高档 * (1 + stop_loss_pct)
              涨破上沿再涨 15%，同样是「方向判断已被市场否定」。

        为什么用价格止损而不是「浮亏比例止损」：
            浮亏比例止损在「仓位还没建起来」时会失效——只开了 1 档，
            浮亏 20% 但占总资金只有 2%，此时止损毫无意义。
            价格止损的语义是「市场已经证明我判断错了」，更可靠。
        """
        if self.state["stopped"]:
            return True  # 已停机：后续任何价格都直接忽略

        if self.is_long:
            stop_price = self.levels[0] * (1.0 - self.cfg.stop_loss_pct)
            hit = price <= stop_price
        else:
            stop_price = self.levels[-1] * (1.0 + self.cfg.stop_loss_pct)
            hit = price >= stop_price

        if hit and self.state["positions"]:
            self.log.error(
                "[风控] 价格 %.4f 触及止损线 %.4f（%s方向，止损 %.1f%%），执行全部平仓",
                price, stop_price, self.direction, self.cfg.stop_loss_pct * 100,
            )
            self._close_all(price, "价格止损")
            self.state["stopped"] = True
            self.state["stop_reason"] = f"价格止损 @ {price:.4f}"
            self.store.save(self.state)
            self.db.event("stop_loss",
                          f"价格 {price:.6f} 触及止损线 {stop_price:.6f}，全部平仓并停机",
                          "error")
            self._db_flush(price, equity=True, force=True)
            self.log.error("[风控] 已停机，后续不再开仓。如需恢复请删除状态文件 %s",
                           self.cfg.state_file or "(未启用落盘)")
            return True

        return False

    def _check_flatten(self, price: float) -> bool:
        """处理「一键平仓」请求。返回 True 表示本 tick 已被平仓动作占用。

        和止损/整体止盈的关键区别：平完**不停机**，机器人继续按网格跑。
        用户点这个按钮的意图通常是「先把浮盈/浮亏兑现，继续跑」，
        不是「关掉机器人」——真要关，页面上有单独的「停止」。
        """
        if not self._flatten_requested:
            return False
        self._flatten_requested = False

        if not self.state["positions"]:
            self.log.info("[平仓] 收到一键平仓请求，但当前没有持仓，忽略")
            return False

        self.log.warning("[平仓] 收到一键平仓请求，市价平掉 %d 档（机器人继续运行）",
                         len(self.state["positions"]))
        self._close_all(price, "手动一键平仓")
        # 仓位清零后阶梯要重置：下次建仓重新从第 1 级算起，
        # 否则旧记录会让新一轮的早期浮盈直接跳过前几级止盈。
        self.state["tp_done"] = []
        self.store.save(self.state)
        self.db.event("flatten", f"手动一键平仓 @ {price:.6f}（机器人继续运行）", "warn")
        self._db_flush(price, equity=True, force=True)
        return True

    def _check_take_profit(self, price: float) -> None:
        """按配置的触发口径分派到具体实现。

        三种口径的「平仓动作」完全相同（都走 _close_position，FIFO、扣手续费、
        记盈亏），差别只在「哪一刻算该落袋」。把这一层单独抽出来，是为了
        让策略主流程不需要知道自己用的是哪一种，也方便回测里逐口径对比。
        """
        mode = self.cfg.tp_mode
        if mode == "level":
            self._check_tp_level(price)
        elif mode == "step":
            self._check_tp_step(price)
        else:
            self._check_tp_ladder(price)

    def _check_tp_level(self, price: float) -> None:
        """逐档止盈：每一档按自己的开仓价算收益率，到线就单独平掉它。

        与整体口径的本质区别：
            这里不看「这批货整体赚了多少」。刚建第一档时价格反弹 1.5%，
            整体浮盈率就是 1.5%，全身而退；而压了 8 档、均价被摊低之后，
            价格要涨到均价上方 1.5% 才触发——后者更难达到，但一旦达到，
            落袋的绝对金额大得多。

        代价：因为不再等相邻格，做多时价格每涨 1.5% 只卖 1 档，
        涨得越猛卖得越散，趋势行情里会明显跑输「一直拿到趋势结束」。
        """
        positions = self.state["positions"]
        if not positions:
            return
        thr = self.cfg.tp_level_pct

        # 先开的先平：和整体口径保持同一个 FIFO 顺序，否则两种口径的
        # 「平均持有时长」「平均单笔盈亏」没法横向比较。
        order = sorted(positions.items(),
                       key=lambda kv: (int(kv[1].get("tick", 0)), int(kv[0])))
        closed = 0
        for key, pos in order:
            entry = float(pos["entry"])
            if entry <= 0:
                continue
            ratio = (price - entry) / entry if self.is_long else (entry - price) / entry
            if ratio + 1e-12 < thr:
                continue
            self._close_position(
                int(key), price,
                reason=f"逐档止盈（本档 +{ratio * 100:.2f}% ≥ {thr * 100:.2f}%）",
            )
            closed += 1
        if closed:
            self.state["tp_closes"] = int(self.state.get("tp_closes") or 0) + closed
            self.log.warning("[止盈] 逐档口径：本 tick 平掉 %d 档（单档目标 +%.2f%%）",
                             closed, thr * 100)

    def _check_tp_step(self, price: float) -> None:
        """价格阶梯止盈：从本轮最低开仓价起，每涨 tp_step_pct 就减 tp_step_levels 档。

        为什么不看浮盈率：这种口径服务的是「跌下来接了一堆货，反弹到某个位置
        先还一部分」的直觉。价格位置是事先就能画在图上的线，
        浮盈率则随均价漂移，盘中很难预判会在哪触发。

        锚点会跟着新低下移：
            做多时只要又开出一档更便宜的仓，说明本轮低点刷新了，
            止盈线整体下移、已减批次归零。否则一波 -20% 之后，
            老的锚点高悬在上方，反弹再多也触发不了，等于止损失效。
        """
        positions = self.state["positions"]
        if not positions:
            # 空仓即本轮结束，把游标清干净，下一轮重新从新低算起
            if self.state.get("tp_anchor") or self.state.get("tp_step"):
                self.state["tp_anchor"] = 0.0
                self.state["tp_step"] = 0
                self.store.save(self.state)
            return

        step_pct = self.cfg.tp_step_pct
        per_step = self.cfg.tp_step_levels
        entries = [float(p["entry"]) for p in positions.values()]
        # 做多取最低开仓价（成本最便宜的那档），做空取最高（卖得最贵的那档）
        anchor_now = min(entries) if self.is_long else max(entries)

        anchor = float(self.state.get("tp_anchor") or 0.0)
        step = int(self.state.get("tp_step") or 0)
        moved = (anchor <= 0
                 or (self.is_long and anchor_now < anchor - 1e-12)
                 or (not self.is_long and anchor_now > anchor + 1e-12))
        if moved:
            anchor = anchor_now
            step = 0
            self.state["tp_anchor"] = anchor
            self.state["tp_step"] = 0

        while self.state["positions"]:
            if self.is_long:
                trig = anchor * (1.0 + step_pct * (step + 1))
                hit = price >= trig - 1e-12
            else:
                trig = anchor * (1.0 - step_pct * (step + 1))
                hit = price <= trig + 1e-12
            if not hit:
                break

            order = sorted(self.state["positions"].items(),
                           key=lambda kv: (int(kv[1].get("tick", 0)), int(kv[0])))
            closed = 0
            for key, _pos in order[:per_step]:
                self._close_position(
                    int(key), price,
                    reason=(f"价格阶梯止盈 第{step + 1}批"
                            f"（较锚点 {anchor:.4f} 涨 {step_pct * (step + 1) * 100:.1f}%）"),
                )
                closed += 1

            step += 1
            self.state["tp_step"] = step
            self.state["tp_closes"] = int(self.state.get("tp_closes") or 0) + closed
            self.store.save(self.state)
            self.log.warning(
                "[止盈] 价格阶梯 第%d 批触发：现价 %.4f ≥ %.4f（锚点 %.4f + %.1f%%），"
                "减 %d 档", step, price, trig, anchor, step_pct * step * 100, closed,
            )
            if closed == 0:
                # 理论上不会发生（上面已经判过有仓），保底防死循环
                break

    def _check_tp_ladder(self, price: float) -> None:
        """分段止盈：整体浮盈率每跨过一级触发线，就减掉对应比例的仓位。

        三个容易踩错的地方，都在代码里固定下来：
            1) 分母是「持仓成本」而不是保证金或本金：与杠杆无关，
               3 倍杠杆不会让 5% 的浮盈变成 15%（见 position_unrealized_ratio）。
            2) 减仓按 FIFO（先平最早开的档）：早期档位的浮盈最厚，
               先落袋它们，账户曲线的回撤最小；也让「持有时长」统计有意义。
            3) 已触发的级别记进 state["tp_done"] 并落盘：
               不落盘的话，重启后浮盈仍在触发线之上，会把同一级再平一遍。
        """
        ladder = self.cfg.tp_ladder
        positions = self.state["positions"]

        # 空仓时重置阶梯记录，为下一轮建仓做好准备
        if not positions:
            if self.state.get("tp_done"):
                self.state["tp_done"] = []
                self.store.save(self.state)
            return
        if not ladder:
            return

        ratio = position_unrealized_ratio(positions, price, self.is_long)
        done: List[int] = list(self.state.get("tp_done") or [])

        for i, (trig, frac) in enumerate(ladder):
            if i in done or ratio < trig:
                continue

            # 按「整档」平，四舍五入到最近的档数（至少 1 档）。
            # 为什么不按数量精确切：网格每档是一个完整单元，
            # 切出半档会让 state 里出现「0.37 档」这种非标准记录，
            # 后续「涨一格平一档」的配对逻辑、胜率统计都得跟着改。
            # 代价是实际减仓比例与设定值有半个档的偏差（4 档时约 ±12.5%），
            # 所以日志里把「实际平掉几档 / 占多少」写清楚，不让用户猜。
            total_levels = len(positions)
            n_close = max(1, min(total_levels, int(round(frac * total_levels))))

            # tick 小的档开得早；同一 tick 内开的按档位索引排，保证顺序稳定
            order = sorted(positions.items(),
                           key=lambda kv: (int(kv[1].get("tick", 0)), int(kv[0])))
            closed_qty = 0.0
            for key, pos in order[:n_close]:
                closed_qty += float(pos["qty"])
                self._close_position(
                    int(key), price,
                    reason=f"分段止盈 L{i + 1}（浮盈 {trig * 100:.1f}% / 目标减 {frac * 100:.0f}%）",
                )

            done.append(i)
            self.state["tp_done"] = done
            self.state["tp_closes"] = int(self.state.get("tp_closes") or 0) + n_close
            self.log.warning(
                "[止盈] 阶梯 %d 触发：整体浮盈 %.2f%% ≥ %.2f%%，目标减仓 %.0f%%，"
                "实际平掉 %d/%d 档（%.4f）",
                i + 1, ratio * 100, trig * 100, frac * 100,
                n_close, total_levels, closed_qty,
            )
            self.store.save(self.state)

            if not self.state["positions"]:
                # 一级就清空了（frac=100%），后面的级别没有意义
                self.state["tp_done"] = []
                self.store.save(self.state)
                break

    def _close_all(self, price: float, reason: str) -> None:
        # 全部平仓只在两种情况下发生：价格止损、整体止盈。
        # 两者都是「终止交易」而非「继续网格」，所以平完会置 stopped，不再开新仓。
        """把当前所有持仓一次性平掉。

        用 list(...) 包一层是必须的：_close_position 内部会 del 字典元素，
        直接迭代原字典会抛 "dictionary changed size during iteration"。
        """
        idxs = sorted(int(k) for k in self.state["positions"].keys())
        self.log.warning("[风控] 开始全部平仓，共 %d 档（原因：%s）", len(idxs), reason)
        # 做多从高到低平、做空从低到高平，纯粹是为了日志顺序好看，
        # 市价单在同一 tick 内的成交价差异可以忽略。
        for idx in (reversed(idxs) if self.is_long else idxs):
            self._close_position(idx, price, reason=reason)
        # 逐档平仓时 DB 写入被节流了，这里补一次收尾，保证「平完就清零」立刻可见
        self._db_flush(price, equity=True, force=True)

    # ------------------------------------------------------------------
    # 汇总
    # ------------------------------------------------------------------
    def summary(self) -> Dict[str, float]:
        """当前账户摘要（含浮盈）。价格用最后一笔处理过的价格。"""
        price = self.prev_price or self.cfg.base_price
        return summarize(self.state["positions"], self.state["realized_pnl"],
                         self.state["fees"], price, self.is_long)

    def _update_equity(self, price: float) -> None:
        """更新净值峰值和最大回撤。

        为什么必须每个 tick 都算：
            最大回撤是「过程中最疼的那一刻」，不是「最后亏了多少」。
            只在结束时算，一个先亏 800 再赚回来的策略会显示零回撤，
            但这种策略实盘里你根本拿不住——这个指标就是给「拿不拿得住」用的。
        """
        equity = (self.state["realized_pnl"]
                  + position_unrealized(self.state["positions"], price, self.is_long))
        if equity > self.peak_equity:
            self.peak_equity = equity
        dd = self.peak_equity - equity
        if dd > self.max_drawdown:
            self.max_drawdown = dd
            # 回撤百分比的分母用「峰值净值 + 最大投入」，避免净值接近 0 时算出几百%
            base = abs(self.peak_equity) + self.cfg.max_capital
            self.max_drawdown_pct = dd / base if base > 0 else 0.0

    # ------------------------------------------------------------------
    # 展示
    # ------------------------------------------------------------------
    def _print_header(self) -> None:
        """启动时打印参数和档位表，方便一眼确认配置没写错。"""
        c = self.cfg
        self.log.info("=" * 78)
        self.log.info("SOL 单向网格（%s）  启动于 %s",
                      "只做多 long" if self.is_long else "只做空 short", now_str())
        for line in c.describe():
            self.log.info("%s", line)
        self.log.info("价格区间=[%.4f, %.4f]  共 %d 档  状态文件=%s",
                      self.levels[0], self.levels[-1], len(self.levels),
                      c.state_file or "未启用")
        # 闸门参数必须打印出来。它会在行情中途改变「开不开仓」的结论，
        # 不打印的话，事后复盘看到「明明有下穿却没开」会完全找不到原因。
        if c.offline:
            self.log.warning("离线模式：价格来自本地随机游走，不连接任何交易所，"
                             "成交和盈亏仅用于验证流程，无任何市场含义")
        self.log.info("开仓闸门=%s  监管线=%d格  去化率下限=%.0f%%  恢复线=%.0f%%  监控线程=%s",
                      "开" if c.monitor_enabled else "关",
                      c.monitor_buy_trigger, c.monitor_min_sell_ratio * 100,
                      c.monitor_resume_ratio * 100,
                      "开" if c.monitor_thread else "关")
        self.log.info("-" * 78)
        self._log_levels()
        self.log.info("=" * 78)

    def _log_levels(self) -> None:
        """打印档位表。

        档数少（<=40）时全量打印，方便逐档核对；
        档数多（100 格很常见）时只打两端，否则每次启动要写 100 多行日志，
        把真正的成交记录挤到屏幕外——启动日志的价值是「确认参数」，
        不是「把整张表抄一遍」，中间档位差价用格宽就能算出来。
        """
        n = len(self.levels)
        top_mark = "  <- 最高档，不开多" if self.is_long else ""
        bottom_mark = "  <- 最低档，不开空" if not self.is_long else ""

        if n <= 40:
            for i in range(n - 1, -1, -1):
                mark = top_mark if i == n - 1 else (bottom_mark if i == 0 else "")
                self.log.info("  第%2d档  %10.4f%s", i, self.levels[i], mark)
            return

        # 档数多：从高到低打印前 5 档，中间省略，再打印最低 5 档
        edge = 5
        for i in range(n - 1, n - 1 - edge, -1):
            mark = top_mark if i == n - 1 else ""
            self.log.info("  第%3d档  %10.4f%s", i, self.levels[i], mark)
        self.log.info("   ...  中间省略 %d 档（相邻档差 %.3f%%）  ...",
                      n - edge * 2, self.cfg.grid_pct * 100)
        for i in range(edge - 1, -1, -1):
            mark = bottom_mark if i == 0 else ""
            self.log.info("  第%3d档  %10.4f%s", i, self.levels[i], mark)

    def _log_status(self, price: float, force: bool = False) -> None:
        """打印当前持仓和盈亏概况。

        log_every_ticks 控制频率：实盘 3 秒一 tick，设 20 就是每分钟一行；
        回测设 1，每一根 K 线都留痕，方便逐步对账。
        force=True 时无视频率限制（启动第一帧、退出前最后一帧必须打）。
        """
        self._update_equity(price)
        if not force and self.cfg.log_every_ticks > 1:
            if self.tick % self.cfg.log_every_ticks != 0:
                return

        positions = self.state["positions"]
        # 闸门摘要挂在每行状态日志末尾，这样成交日志和风控状态在同一个时间轴上，
        # 复盘时能直接看出「是哪一刻开始不买的」。
        gate_txt = self.gate.summary(self.state["open_count"],
                                     self.state["close_count"], self.direction)

        if not positions:
            self.log.info("[状态] 价格 %.4f | 空仓 | 已实现 %s | %s",
                          price, fmt_money(self.state["realized_pnl"]), gate_txt)
            return

        unrealized = position_unrealized(positions, price, self.is_long)
        cost = sum(p["entry"] * p["qty"] for p in positions.values())
        total = self.state["realized_pnl"] + unrealized
        self.log.info(
            "[状态] 价格 %.4f | 持仓 %d 档 | 成本 %.2fU | 浮盈 %s | 累计净额 %s | %s",
            price, len(positions), cost,
            fmt_money(unrealized), fmt_money(total), gate_txt,
        )

    def _log_heartbeat(self, price: float) -> None:
        """心跳日志：证明「进程还活着、还在拉价格」。

        为什么单独做一条心跳：
            网格最大的风险不是亏钱，是「进程早就挂了但你不知道」。
            成交量稀疏时日志可能几小时没有任何输出，看起来和死了一样。
            有了心跳，`tail -f` 一眼就能判断进程健康状况。
        """
        elapsed = time.time() - self.started_at
        s = summarize(self.state["positions"], self.state["realized_pnl"],
                      self.state["fees"], price, self.is_long)
        self.log.info(
            "[心跳] 运行 %.1f 分钟 | tick=%d | 价格 %.4f | 持仓 %d 档 | 合计 %s | "
            "成交 %d 笔 | 最大回撤 %.2fU | %s",
            elapsed / 60.0, self.tick, price, int(s["open_levels"]),
            fmt_money(s["total"]), self.state["trades"],
            self.max_drawdown,
            "已停机" if self.state["stopped"] else "运行中",
        )

    def _print_session_summary(self) -> None:
        """退出时打印本次运行的完整汇总。

        这一段是「复盘的唯一入口」：日志文件几十兆，但只需要看这十几行。
        字段设计对应回测报告，方便把实盘结果和回测结果直接横向对比。
        """
        s = self.summary()
        closes = self.state["close_count"]
        win_rate = self.wins / closes if closes else 0.0
        avg_pnl = self.state["realized_pnl"] / closes if closes else 0.0
        elapsed = time.time() - self.started_at

        self.log.info("=" * 78)
        self.log.info("[汇总] 本次运行结束  方向=%s  时长=%.1f 分钟  tick=%d",
                      self.direction, elapsed / 60.0, self.tick)
        self.log.info("[汇总] %s", format_summary(s))
        # 盈亏比：没有亏损单时不能直接算除法（会得到 inf 或 ZeroDivisionError）。
        # 网格策略在一段顺风行情里经常「全胜」，这个分支一定会走到。
        if not closes:
            pl_txt = "—"
        elif self.gross_loss == 0:
            pl_txt = "∞（本期无亏损单）"
        else:
            pl_txt = f"{self.gross_profit / abs(self.gross_loss):.2f}"

        self.log.info("[汇总] 成交 %d 笔（开 %d / 平 %d）  胜 %d / 负 %d  胜率 %.1f%%",
                      self.state["trades"], self.state["open_count"],
                      self.state["close_count"], self.wins, self.losses,
                      win_rate * 100)
        self.log.info("[汇总] 平均每笔净利 %s  盈亏比 %s  峰值持仓 %d 档  峰值敞口 %.2fU",
                      fmt_money(avg_pnl), pl_txt,
                      self.state["peak_levels"],
                      self.state["peak_levels"] * self.cfg.order_notional)
        self.log.info("[汇总] 手续费合计 %.4fU（占总盈亏 %.1f%%）  最大回撤 %.2fU (%.1f%%)",
                      self.state["fees"],
                      (self.state["fees"] / abs(s["total"]) * 100) if s["total"] else 0.0,
                      self.max_drawdown, self.max_drawdown_pct * 100)
        if self.state["stopped"]:
            self.log.warning("[汇总] 策略已停机：%s", self.state["stop_reason"] or "未知原因")
        self.log.info("=" * 78)


# =============================================================================
# 命令行入口
# =============================================================================


def build_config(args: argparse.Namespace) -> GridConfig:
    """把命令行参数翻译成 GridConfig。

    单独抽出来的原因：回测器 backtest.py 也要用同一套翻译逻辑，
    保证「实盘怎么配」和「回测怎么配」用的是同一份代码，不会出现
    回测用 0.4% 格宽、实盘忘了改还是 1.2% 这种对不上的情况。
    """
    cfg = GridConfig(
        symbol=args.symbol,
        dry_run=not args.live,        # 默认永远是模拟盘，必须显式 --live 才实盘
        offline=args.offline,         # 完全不联网，用本地随机游走价格验证流程
        base_price=args.base_price,
        grid_pct=args.grid_pct,
        # 费率：--fee-rate > 0 视为手填（关闭自动），否则启动时问交易所要真实值。
        # --no-fee-auto 让「完全离线/不想多一次请求」的场景仍能跑。
        fee_rate=(getattr(args, "fee_rate", 0.0) or 0.0005),
        # --offline 时没有交易所可问，必须按手填/兜底费率当场判定，
        # 否则「离线跑 0.05% 格宽」会一路放行到开仓。
        fee_rate_auto=(not args.offline) and not (
            getattr(args, "fee_rate", 0.0) or getattr(args, "no_fee_auto", False)),
        allow_thin_grid=bool(getattr(args, "allow_thin_grid", False)),
        refresh_markets=bool(getattr(args, "refresh_markets", False)),
        grid_count_down=args.down,
        grid_count_up=args.up,
        order_notional=args.notional,
        max_open_levels=args.max_levels,
        leverage=args.leverage,
        stop_loss_pct=args.stop_loss,
        # 分段止盈：页面上填 "5:30,10:30,15:100"，这里解析成 ((0.05,0.3),...)。
        # 解析失败会在 GridConfig 构造时抛 ValueError，启动即失败——
        # 比跑到第一次触发时才出错强得多。
        tp_ladder=parse_tp_ladder(getattr(args, "tp_ladder", "") or ""),
        tp_mode=getattr(args, "tp_mode", "level") or "level",
        tp_level_pct=getattr(args, "tp_level_pct", 0.003),
        tp_step_pct=getattr(args, "tp_step_pct", 0.02),
        tp_step_levels=getattr(args, "tp_step_levels", 2),
        poll_interval=args.interval,
        state_file=args.state_file,
        stop_file=getattr(args, "stop_file", None),
        journal_file=args.journal_file,
        # 实例标识与落库。DSN 优先级：命令行 > 环境变量 > 空（不落库）。
        # 环境变量优先于「写死在 unit 文件里」是为了让同一个 unit
        # 跑多份实例时不用复制粘贴密码到 10 个 service 文件里。
        instance_key=(getattr(args, "instance_key", "") or "").strip(),
        mysql_dsn=(getattr(args, "mysql_dsn", "") or "").strip()
                  or (os.getenv("SOLGRID_MYSQL_DSN", "") or "").strip(),
        mysql_enabled=not getattr(args, "no_mysql", False),
        direction=args.direction,
        exchange=args.exchange,
        sandbox=args.sandbox,
        hedge_mode=args.hedge_mode,
        # 命令行优先，其次环境变量。代理放环境变量的好处：
        # systemd 里写一行 HTTPS_PROXY 就够了，不用改 unit 文件里的启动命令
        proxy=(args.proxy or os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
               or os.getenv("HTTP_PROXY") or os.getenv("http_proxy") or ""),
        log_dir=args.log_dir,
        log_level=args.log_level,
        log_console=not args.quiet,
        log_every_ticks=args.log_every,
        monitor_enabled=not args.no_gate,
        monitor_buy_trigger=args.gate_trigger,
        monitor_min_sell_ratio=args.gate_ratio,
        monitor_resume_ratio=args.gate_resume,
        monitor_thread=not args.no_monitor,
    )

    # API 凭证只从环境变量读，绝不接受命令行参数。
    # 命令行参数会留在 shell history 和 ps 输出里，等于把密钥贴到公告板上。
    # 三种命名都认：通用名 EXCHANGE_KEY 优先，兼容老配置里的 BINANCE_KEY。
    if args.live:
        cfg.api_key = os.getenv("EXCHANGE_KEY") or os.getenv("BINANCE_KEY", "")
        cfg.api_secret = os.getenv("EXCHANGE_SECRET") or os.getenv("BINANCE_SECRET", "")
        cfg.password = os.getenv("EXCHANGE_PASSPHRASE", "")
        if not cfg.api_key or not cfg.api_secret:
            where = "币安合约测试网(testnet.binancefuture.com)" if args.sandbox else "交易所"
            raise SystemExit(
                f"实盘模式需要 API 凭证（{where}）：\n"
                f"  export BINANCE_KEY=...   BINANCE_SECRET=...\n"
                f"  或 export EXCHANGE_KEY=... EXCHANGE_SECRET=...\n"
                f"注意：--sandbox 用的是测试网密钥，与主网密钥不通用"
            )
    return cfg


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """命令行参数定义。所有参数都有默认值，裸跑也能启动。"""
    p = argparse.ArgumentParser(
        description="SOL 单向网格策略（支持做多 / 做空）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--direction", choices=("long", "short"), default="long",
                   help="long=只做多（现货可跑）, short=只做空（需合约）")
    p.add_argument("--symbol", default="SOL/USDT:USDT", help="ccxt 交易对")
    p.add_argument("--base-price", type=float, default=0.0,
                   help="网格基准价，0=自动取启动时最新价（强烈建议用 0）")
    p.add_argument("--exchange", default="binance",
                   choices=("binance", "okx", "bybit", "gate", "kucoin"),
                   help="交易所（ccxt id）")
    p.add_argument("--sandbox", action="store_true",
                   help="走测试网（币安合约测试网 testnet.binancefuture.com，假钱真撮合）")
    p.add_argument("--proxy", default=None,
                   help="HTTP(S) 代理，如 http://127.0.0.1:7890；默认读环境变量 HTTPS_PROXY")
    p.add_argument("--hedge-mode", action="store_true",
                   help="账户是双向持仓时加这个（否则下单报 position side 不匹配）")
    p.add_argument("--grid-pct", type=float, default=0.0015,
                   help="格宽（小数，0.0015=0.15%%）。必须 ≥ 2× 往返手续费，否则拒绝启动")
    p.add_argument("--fee-rate", type=float, default=0.0,
                   help="手填 taker 费率（0.0005=0.05%%）。默认 0=启动时按交易所真实费率自动取")
    p.add_argument("--no-fee-auto", action="store_true",
                   help="不联网取真实费率，用 --fee-rate 或默认 0.05%% 估算")
    p.add_argument("--allow-thin-grid", action="store_true",
                   help="允许格宽低于往返手续费（每格必赔，仅供对照实验）")
    p.add_argument("--refresh-markets", action="store_true",
                   help="忽略本地 cache/ 里的交易对元数据，强制重新拉取"
                        "（交易所调了精度/最小下单量、下单被拒时用）")
    p.add_argument("--down", type=int, default=50, help="基准价下方档数")
    p.add_argument("--up", type=int, default=50, help="基准价上方档数")
    p.add_argument("--notional", type=float, default=20.0, help="单格名义金额 USDT")
    p.add_argument("--max-levels", type=int, default=60, help="最大同时持仓档数")
    p.add_argument("--leverage", type=int, default=3, help="杠杆倍数（仅合约）")
    p.add_argument("--stop-loss", type=float, default=0.15, help="价格止损比例，0.15=15%%")
    p.add_argument("--tp-ladder", default="",
                   help="分段止盈阶梯，如 '5:30,10:30,15:100' = 整体浮盈5%%减30%%、"
                        "10%%再减30%%、15%%清空；留空表示不启用。仅 tp-mode=avg 生效")
    p.add_argument("--tp-mode", default="level", choices=("avg", "level", "step"),
                   help="止盈触发口径：level=每档各自收益率（默认，每笔盈亏可单独算清）；"
                        "avg=整体浮盈率分档；step=按价格自最低点涨幅分批")
    p.add_argument("--tp-level-pct", type=float, default=0.003,
                   help="tp-mode=level 时单档收益率触发线，0.003=0.3%%")
    p.add_argument("--tp-step-pct", type=float, default=0.02,
                   help="tp-mode=step 时每涨多少触发一批，0.02=2%%")
    p.add_argument("--tp-step-levels", type=int, default=2,
                   help="tp-mode=step 时每批减几档")
    p.add_argument("--interval", type=float, default=3.0, help="轮询间隔秒")
    p.add_argument("--state-file", default=None, help="状态文件路径，默认按方向自动生成")
    p.add_argument("--stop-file", default=None,
                   help="停止标记文件，外部写入后本进程优雅退出；"
                        "默认是 {状态文件}.stop")
    p.add_argument("--instance-key", default="",
                   help="实例唯一标识，默认 symbol|direction|env|dry；多币种并发时必须各不相同")
    p.add_argument("--mysql-dsn", default="",
                   help="MySQL DSN，如 mysql://user:pass@host:3306/solgrid；"
                        "默认读环境变量 SOLGRID_MYSQL_DSN，两者都空则不落库")
    p.add_argument("--no-mysql", action="store_true",
                   help="强制关闭落库（即使配了 DSN）")
    p.add_argument("--journal-file", default=None,
                   help="成交账本(JSONL)路径，默认=状态文件+.trades.jsonl；传空串关闭")
    p.add_argument("--live", action="store_true", help="实盘（默认模拟盘）")
    p.add_argument("--offline", action="store_true",
                   help="完全离线：不连交易所，用本地随机游走价格跑通流程（验证部署用）")
    p.add_argument("--log-dir", default="logs", help="日志目录")
    p.add_argument("--log-level", default="INFO", help="日志级别 DEBUG/INFO/WARNING/ERROR")
    p.add_argument("--log-every", type=int, default=20, help="每 N 个 tick 打一行状态日志")
    p.add_argument("--quiet", action="store_true", help="不输出到控制台，只写文件")
    p.add_argument("--no-gate", action="store_true", help="关闭持仓健康度闸门")
    p.add_argument("--no-monitor", action="store_true", help="关闭只读监控线程")
    p.add_argument("--gate-trigger", type=int, default=30, help="闸门监管线：开仓到多少格开始管")
    p.add_argument("--gate-ratio", type=float, default=0.66, help="去化率低于此值则暂缓开仓")
    p.add_argument("--gate-resume", type=float, default=0.75, help="去化率回升到此值恢复开仓")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        cfg = build_config(args)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2
    except ValueError as exc:
        # 参数校验失败（含格宽 < 往返手续费、闸门线矛盾）。
        # 这类错误是「照着提示改一下就能跑」的，不该输出 traceback ——
        # 堆栈会把真正要读的那一句淹掉。
        print(f"\n参数错误：{exc}\n", file=sys.stderr)
        return 2

    # 状态文件默认按方向分开。两个方向共用同一个文件的话，
    # 做空进程会把做多进程的持仓读进来当成自己的，账目瞬间错乱。
    #
    # 这个默认值必须写在这里而不是 GridConfig 里：
    #   GridConfig 是纯参数容器，不该知道「文件该叫什么名字」这种部署细节；
    #   而且回测器会显式传 None 表示「绝对不要落盘」，
    #   如果 GridConfig 有默认文件名，回测就会把状态写进实盘文件。
    if cfg.state_file is None:
        # 状态文件名必须带「标的 + 市场 + 方向 + 环境」。
        # 以前只带方向，同时跑 SOL 和 BTC 时两个进程会读写同一份 state，
        # A 的持仓会被 B 当成自己的仓位去平——这是多币种并发下最致命的一类错。
        legacy = f"state_single_{cfg.direction}{'_sandbox' if cfg.sandbox else ''}.json"
        modern = f"state_{cfg.instance_slug}.json"
        # 兼容老部署：默认 SOL 合约做多、且旧文件已存在时沿用旧路径，
        # 避免升级后「凭空变成空仓」（旧持仓还在旧文件里，新进程读不到）。
        if (cfg.symbol == "SOL/USDT:USDT" and os.path.exists(legacy)
                and not os.path.exists(modern)):
            cfg.state_file = legacy
        else:
            cfg.state_file = modern

    # 启动要花十几秒的地方是「拉交易所费率 / 行情」（apply_real_fee、
    # fetch_last_price）。这段时间主循环还没跑，标志位管不到，
    # 如果外部已经点了停止（网页写的标记文件），就别再白跑网络请求了。
    stop_path = ""
    if cfg.stop_file:
        stop_path = str(cfg.stop_file)
    elif cfg.state_file:
        stop_path = str(cfg.state_file) + ".stop"
    if _stop_flag_pending(stop_path):
        print(f"\n检测到停止标记 {stop_path}，未建仓即退出（没有产生任何订单）\n")
        return 0

    # 手续费率必须在建仓之前就定下来，理由有两个：
    #   1) 格宽门槛要拿真实费率判（现货 0.2% 和合约 0.05% 差 4 倍，
    #      用兜底值判会得出相反结论）；
    #   2) 模拟盘的手续费是按 cfg.fee_rate 扣的，晚一步设就等于
    #      前几个 tick 的成本是错的。
    # 放在这里而不是 GridConfig 构造里：构造是纯函数，不该联网；
    # 而且回测要能构造同样的配置而不发请求。
    if cfg.fee_rate_auto and not cfg.offline:
        # 这一段是启动里最容易「看起来卡住」的地方：拉交易对元数据 + 读费率。
        # 先说一句在干什么，用户才知道该等还是该点停止。
        print(f"[启动] 正在向 {cfg.exchange} 取真实费率与交易对精度…"
              f"（首次约 8 秒，之后走 cache/ 缓存约 1 秒）", flush=True)
        t_fee = time.time()
        try:
            print(apply_real_fee(cfg))
            print(f"[启动] 费率阶段耗时 {time.time() - t_fee:.1f}s", flush=True)
        except ValueError as exc:
            # 格宽不达标的拒绝信息是给人看的操作指引，不要包成 traceback
            print(f"\n{exc}\n", file=sys.stderr)
            return 2

    # 基准价 0 = 自动取当前价。
    # 必须放在构造函数之前：档位表是 bot.__init__ 里用 base_price 算出来的，
    # 等进了 run() 再改就已经晚了，网格会按 0 铺开（全部档位=0）。
    if cfg.base_price <= 0 and not cfg.offline:
        try:
            cfg.base_price = fetch_last_price(cfg)
        except SystemExit as exc:
            print(exc, file=sys.stderr)
            return 2
        print(f"基准价已自动设为最新价 {cfg.base_price:.4f}"
              f"（交易所={cfg.exchange}{'，测试网' if cfg.sandbox else ''}）")
    elif cfg.base_price <= 0 and cfg.offline:
        # 离线模式没有行情源，只能给个名义价格，反正不产生真实盈亏
        cfg.base_price = 150.0
        print("离线模式：行情源不存在，基准价固定用 150（仅用于跑通流程）")

    try:
        SingleGridBot(cfg).run()
    except Exception as exc:  # 兜底：把崩溃原因写进日志再退出，而不是只留一个 traceback
        logging.getLogger("SOL-单向网格").exception("进程异常退出: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
