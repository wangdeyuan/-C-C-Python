# -*- coding: utf-8 -*-
"""
monitor.py — 网格「仓位健康度」监控与开仓闸门
================================================================================

【你要的规则，翻译成代码】

    原始描述：「价格区间划 100 格，买入的格子已经 30 个，但卖出的不到 20 个，就暂缓买入」

    这句话里其实藏了两个变量，必须拆开：
        open_count  —— 累计开仓格数（只增不减）
        close_count —— 累计平仓格数（只增不减）

    两个派生指标：
        in_flight  = open_count - close_count   「在途库存」，现在压着多少个格子没出来
        close_ratio = close_count / open_count  「去化率」，开进去的货平掉了几成

    暂停条件：open_count >= 30 且 close_count < 20
              -> 等价于 open_count >= 30 且 close_ratio < 0.667
              -> 也就是「量已经够大，但去化率不达标」

【做多和做空用的是同一套闸门】

    注意这里的 open/close 是「开仓/平仓」，不是「买入/卖出」：

        做多网格：开仓 = 买入，平仓 = 卖出
        做空网格：开仓 = 卖出开空，平仓 = 买入平空

    所以闸门逻辑对两个方向完全一样，不需要写两份。
    方向只在「日志文案」上有区别（打印「开多」还是「开空」），
    这个区别通过 direction 参数传进来，不影响任何判定。

    这一点很重要：如果按「买/卖笔数」来算，做空网格里
    「卖出」既可能是开仓也可能是平仓，指标会彻底算错。

【为什么不能只写一个 in_flight 阈值】

    直觉上「开 30 平 20 就停」等于「持仓 10 格就停」，那它和 max_open_levels=10
    有什么区别？区别很大：

        open=8,  close=0  -> in_flight=8,  ratio=0.00
        open=30, close=20 -> in_flight=10, ratio=0.67

    如果只看 in_flight，这两个状态没差多少（8 vs 10）。
    但它们的含义完全不同：
        前者是「刚开机，正常建仓，本来就该一个都没平」——不该拦
        后者是「跑了很久，开了一大堆却只平掉三分之二，明显在下跌里不停接货」——该拦

    所以必须同时看「量」（够不够多，样本有没有意义）和「率」（去化是否健康）。
    这就是为什么 open_trigger 前置门槛不能省——它保证策略在冷启动阶段不被误杀。

【为什么一定要滞回（hysteresis）】

    假设只设一个阈值：ratio < 0.66 暂停，ratio >= 0.66 恢复。
    那么 open=30 close=20 时 ratio=0.667 刚好恢复 -> 再开一格 open=31 -> ratio=0.645 -> 又暂停
    -> 平一格 -> 恢复 -> 再开 -> 再暂停…… 每个 tick 都在开开停停，手续费和日志都会炸。

    解法：暂停和恢复用两条不同的线，中间留一条缓冲带。
        暂停线 ratio < 0.66
        恢复线 ratio >= 0.75
    恢复后要连续平掉几格、ratio 爬到 0.75 以上才重新放行，中间这段抖动全被吃掉。
    温控器、电池充电阈值都是同一个原理。

【线程模型（重要）】

    原始需求说「加一个监控线程」。这里必须分清两件事：

    (1) 「暂缓开仓」这个决策，绝不能放在独立线程里做。
        因为决策要和下单在同一个上下文里，否则:
            线程 A 检查「可以开」-> 线程 B 也检查「可以开」-> 两笔单都下了
        经典 TOCTOU（check-then-act）竞态。
        所以 BuybackGate.evaluate() 是纯函数 + 内部状态，由主循环同步调用。

    (2) 独立线程只做「只读的观察者」：定时打印健康度面板、触发告警推送。
        它读取的是一份由主循环整体覆盖的快照（单次赋值在 CPython 里是原子的），
        不做任何锁，也不会阻塞交易。线程挂了也不影响策略跑。

    一句话：决策在主循环，观察在线程。两者读同一份快照，互不干扰。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional


# =============================================================================
# 1. 闸门判定结果
# =============================================================================


@dataclass
class GateResult:
    """一次闸门判定的完整结果。

    除了 allow_open 这个结论，还把中间量全部带出来，
    是为了让日志能打印「为什么暂停」，而不是只打印「暂停了」。
    线上排查时，后者等于没信息。
    """

    allow_open: bool       # 最终结论：这一格能不能开
    paused: bool           # 是否处于暂停状态（含滞回判断后的结果）
    open_count: int        # 累计开仓格数
    close_count: int       # 累计平仓格数
    close_ratio: float     # 去化率 = close / open
    in_flight: int         # 在途库存 = open - close
    reason: str            # 人类可读的原因，直接进日志

    @property
    def ratio(self) -> float:
        """去化率的别名。有些调用方习惯用 ratio，保留一个只读属性避免改名扩散。"""
        return self.close_ratio


# =============================================================================
# 2. 开仓闸门
# =============================================================================


class BuybackGate:
    """基于「开仓/平仓平衡度」的开仓闸门。

    这个类不接触交易所、不接触价格，只吃两个计数器，吐出「能不能开」。
    保持这种纯粹性有三个好处：
        1) 单元测试极好写——不用 mock 任何网络对象
        2) 可以直接丢进回测循环里，和实盘跑的是同一段判定逻辑
        3) 做多/做空共用一份实现，不会出现「两套代码两种行为」

    参数命名说明：
        open_trigger    累计开仓到多少格才开始监管（冷启动豁免线）
        min_close_ratio 去化率低于它就暂停开仓
        resume_ratio    去化率回到这个值才恢复（必须 > min_close_ratio）
    """

    def __init__(
        self,
        open_trigger: int = 30,
        min_close_ratio: float = 0.66,
        resume_ratio: float = 0.75,
        enabled: bool = True,
    ):
        # 参数自检：恢复线必须严格高于暂停线，否则滞回带不存在，会疯狂抖动
        if resume_ratio <= min_close_ratio:
            raise ValueError(
                f"resume_ratio({resume_ratio}) 必须大于 min_close_ratio({min_close_ratio})，"
                f"否则两条线重合，闸门会每个 tick 开合一次"
            )

        self.open_trigger = int(open_trigger)
        self.min_close_ratio = float(min_close_ratio)
        self.resume_ratio = float(resume_ratio)
        self.enabled = bool(enabled)

        self.paused = False          # 当前是否处于暂停状态
        self.resume_count = 0        # 累计解除暂停次数，用来观察闸门抖动频率
        self.pause_count = 0         # 累计进入暂停次数，和上面一起看就是「开合几次」

    # ------------------------------------------------------------------
    # 核心判定
    # ------------------------------------------------------------------
    def evaluate(self, open_count: int, close_count: int) -> GateResult:
        """输入两个计数器，输出是否允许开仓。

        注意这是「有状态」的：同样的 (open, close) 输入，
        上一次处于暂停还是放行，可能得出不同结论——这正是滞回带的体现。
        所以调用顺序必须是「先 evaluate，再决定开不开」，不能跳着调。
        """
        # 去化率。open_count 为 0 时定义为 1.0（还没开过，谈不上去化差）
        ratio = close_count / open_count if open_count > 0 else 1.0
        in_flight = open_count - close_count

        # 闸门整体关闭时直接放行，但仍然算出指标供日志使用
        if not self.enabled:
            return GateResult(True, False, open_count, close_count, ratio, in_flight, "闸门已关闭")

        # ---- 状态机：两个状态（放行 / 暂停），两条迁移边 ----
        if not self.paused:
            # 放行态 -> 检查是否要收紧
            if open_count >= self.open_trigger and ratio < self.min_close_ratio:
                self.paused = True
                self.pause_count += 1
                reason = (
                    f"开仓 {open_count} 格已超监管线 {self.open_trigger}，"
                    f"但去化率仅 {ratio:.1%}（低于 {self.min_close_ratio:.0%}），暂缓开仓"
                )
            else:
                # 还没到监管线，或者去化率健康，继续放行
                reason = (
                    f"放行（开仓 {open_count} / 平仓 {close_count}，"
                    f"去化率 {ratio:.1%}）"
                )
        else:
            # 暂停态 -> 检查是否可恢复
            if ratio >= self.resume_ratio:
                self.paused = False
                self.resume_count += 1
                reason = f"恢复开仓（去化率回升至 {ratio:.1%}）"
            elif open_count < self.open_trigger:
                # 理论上不会走到这里（open_count 只增不减），但保留这条边防止状态机卡死
                self.paused = False
                reason = f"恢复开仓（开仓量回落至 {open_count} 格，低于监管线）"
            else:
                reason = (
                    f"暂缓开仓中（去化率 {ratio:.1%}，需回升至 {self.resume_ratio:.0%} 才恢复，"
                    f"在途 {in_flight} 格）"
                )

        return GateResult(
            allow_open=not self.paused,
            paused=self.paused,
            open_count=open_count,
            close_count=close_count,
            close_ratio=ratio,
            in_flight=in_flight,
            reason=reason,
        )

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------
    def summary(self, open_count: int, close_count: int, direction: str = "long") -> str:
        """压成一行短文本，塞进状态日志里用。"""
        ratio = close_count / open_count if open_count else 1.0
        flag = "暂停" if self.paused else "放行"
        # 做多叫「买/卖」，做空叫「开空/平空」。文案不同，数字完全一样。
        o, c = ("买", "卖") if direction == "long" else ("开空", "平空")
        return (f"闸门{flag} {o}{open_count}/{c}{close_count} "
                f"去化{ratio:.0%} 在途{open_count - close_count}格")


# =============================================================================
# 3. 只读监控线程
# =============================================================================


class MonitorThread(threading.Thread):
    """周期打印健康度面板的守护线程。

    设计约束（都是踩过坑总结的）：
        - daemon=True：主进程退出时自动结束，不会把程序卡在退出阶段
        - 只读 snapshot：拿到的是一份已经算好的 dict，绝不碰策略内部状态
        - 单次赋值语义：CPython 里 dict 引用赋值是原子的，主循环整体替换快照，
          线程读到的永远是「完整的上一帧」，不会读到写了一半的数据
        - 异常自吞：监控线程自己出错（比如格式化失败）不能拖垮交易主循环
        - 可注入 logger：部署到 Ubuntu 时希望监控面板也写进日志文件，
          这样 journalctl 和 log 文件里都能看到同一条健康度记录
    """

    def __init__(
        self,
        snapshot_fn: Callable[[], Dict[str, Any]],
        interval: float = 10.0,
        on_alert: Optional[Callable[[Dict[str, Any]], None]] = None,
        name: str = "grid-monitor",
        logger: Optional[logging.Logger] = None,
    ):
        super().__init__(name=name, daemon=True)
        self._snapshot_fn = snapshot_fn
        # 下限 1 秒：间隔太短会导致同一份快照被反复打印，刷屏且没有信息增量
        self._interval = max(1.0, float(interval))
        self._on_alert = on_alert
        self._log = logger
        self._stop_event = threading.Event()
        self._last_paused: Optional[bool] = None   # 用于做「状态翻转」告警，避免每轮都推
        self._frames = 0                            # 已输出的帧数，退出时打一行小结

    # ------------------------------------------------------------------
    def run(self) -> None:
        """线程主体：无限循环直到 stop() 被调用。

        先立刻打一帧再进入等待，原因是：interval 通常设 10 秒，
        如果等第一个周期结束才输出，启动后 10 秒内监控面板是空的，
        用户会以为线程没起来。
        """
        self._tick()   # 启动即输出第一帧
        while not self._stop_event.wait(self._interval):
            self._tick()

    def _tick(self) -> None:
        """执行一轮「取快照 -> 渲染 -> 判断告警」。

        所有异常都在这里吞掉：监控是旁路功能，它的任何故障
        都不应该影响交易主循环，更不应该让进程崩掉。
        """
        try:
            snap = self._snapshot_fn()
        except Exception:
            return   # 快照拿不到（比如策略还没初始化完），跳过这一轮

        try:
            self._render(snap)
            self._maybe_alert(snap)
            self._frames += 1
        except Exception:
            pass

    def stop(self) -> None:
        """通知线程退出。设置事件即可，wait() 会立刻返回。"""
        self._stop_event.set()

    @property
    def frames(self) -> int:
        """已经打印了多少帧。用于确认线程是真的在跑，而不是静默死掉。"""
        return self._frames

    # ------------------------------------------------------------------
    def _render(self, snap: Dict[str, Any]) -> None:
        """打印一行健康度。

        同时走 logger 和 print 是有意的：
            - logger 会写进文件，事后 grep 得到
            - print 直接进 stdout，systemd/journalctl 里看得到
        两者内容一致，只是出口不同，不会造成信息分叉。
        """
        paused = snap.get("paused", False)
        mark = "[暂停]" if paused else "[放行]"
        direction = snap.get("direction", "long")
        o, c = ("买", "卖") if direction == "long" else ("开空", "平空")

        line = (
            f"[监控] {time.strftime('%H:%M:%S')} 价格 {snap.get('price', 0):.4f} | "
            f"{mark} {o}{snap.get('open_count', 0)}/{c}{snap.get('close_count', 0)} "
            f"去化{snap.get('close_ratio', 1.0):.0%} 在途{snap.get('in_flight', 0)}格 | "
            f"持仓{snap.get('open_levels', 0)}档 浮盈{snap.get('unrealized', 0):+.1f} "
            f"已实现{snap.get('realized', 0):+.1f}"
        )
        if self._log is not None:
            self._log.info(line)
        else:
            print(line, flush=True)   # flush=True：systemd 下不缓冲，日志才实时可见

    def _maybe_alert(self, snap: Dict[str, Any]) -> None:
        """只在「放行 <-> 暂停」发生翻转时回调告警，避免刷屏。

        真实场景里 on_alert 通常接的是企业微信 / Telegram 推送，
        每 10 秒推一条会被用户拉黑，必须只在状态变化时推。
        """
        paused = snap.get("paused", False)
        if self._last_paused is None:
            self._last_paused = paused
            return
        if paused != self._last_paused:
            self._last_paused = paused
            if self._on_alert:
                self._on_alert(snap)
