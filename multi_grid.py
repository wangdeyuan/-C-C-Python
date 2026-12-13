# -*- coding: utf-8 -*-
"""
multi_grid.py — 多币种网格实例管理器
================================================================================

一句话：一个管理器进程，拉起 N 个 grid_single.py 子进程，
每个子进程跑「一个币种 + 一个市场 + 一个方向」的网格，互不干扰。

为什么要用「子进程」而不是「线程」：
    1) grid_single 注册了 SIGTERM / SIGUSR1 处理器，signal 只能在主线程注册；
    2) 一路实例崩了（交易所返回畸形数据、ccxt 抛异常）不能带崩其它九路；
    3) 「停止某一路」变成确定的事：发信号、等它落盘、确认退出。
    线程版只能靠一个 stop 标志，卡在网络请求里就永远停不下来。

为什么不用 systemd 模板开 10 个 unit：
    模板 unit 适合「固定配置」，但这里的实例集合是用户在页面上勾出来的，
    随时会变。由管理器统一拉起，启停只需要一次信号，日志和状态文件
    也集中在同一个目录，排查时不用在 10 个 unit 之间跳。

用法：
    # 5 个币种 × 合约+现货 = 10 路，跑 10 分钟后自动停（模拟盘）
    python multi_grid.py run --symbols SOL,BTC,ETH,HYPE,BNB --markets swap,spot \
        --mode main-dry --exchange gate --seconds 600 \
        --mysql-dsn mysql://solgrid:pass@127.0.0.1:3306/solgrid

    python multi_grid.py status      # 看每一路的 pid / 状态 / 重启次数
    python multi_grid.py stop        # 优雅停止全部

    # 也可以从 JSON 读完整实例列表（每路参数可以不同）
    python multi_grid.py run --config instances.json

退出码：0 = 正常结束；2 = 参数错误；3 = 没有任何实例启动成功。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from common import grid_fee_verdict, resolve_taker_fees, setup_logger
from storage import MySQLStorage, dsn_from_env

# 白名单。币种必须能在交易所同时找到现货和 U 本位永续，
# 否则页面勾了 10 个、实际只起来 8 个，用户会以为程序有 bug。
SUPPORTED_SYMBOLS = ("SOL", "BTC", "ETH", "HYPE", "BNB")
SUPPORTED_MARKETS = ("swap", "spot")
SUPPORTED_MODES = ("sandbox-dry", "sandbox-live", "main-dry", "main-live")

MAX_RESTARTS = 3            # 单个实例连续崩溃多少次后放弃
RESTART_BACKOFF = (3.0, 10.0, 30.0)
REAP_INTERVAL = 2.0         # 巡检间隔


def symbol_of(coin: str, market: str) -> str:
    """币种 + 市场 -> ccxt 符号。swap 带结算币后缀，spot 不带。"""
    base = f"{coin.upper()}/USDT"
    return f"{base}:USDT" if market == "swap" else base


def slug_of(symbol: str, direction: str, mode: str) -> str:
    """文件名安全的实例标识。必须和 grid_single 的 cfg.instance_slug 一致。"""
    import re
    sym = re.sub(r"[^A-Za-z0-9]", "", symbol)
    env = "sandbox" if mode.startswith("sandbox") else "main"
    flag = "live" if mode.endswith("live") else "dry"
    return f"{sym}-{direction}-{env}-{flag}"


def instance_key_of(symbol: str, direction: str, mode: str) -> str:
    env = "sandbox" if mode.startswith("sandbox") else "main"
    flag = "live" if mode.endswith("live") else "dry"
    return f"{symbol}|{direction}|{env}|{flag}"


class MultiManager:
    def __init__(self, args: argparse.Namespace):
        self.root = os.path.abspath(os.path.dirname(os.path.abspath(__file__)))
        self.state_dir = os.path.abspath(args.state_dir)
        self.log_dir = os.path.abspath(args.log_dir)
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.log_dir, exist_ok=True)

        self.state_path = os.path.join(self.state_dir, "multi_state.json")
        self.log = setup_logger(
            "multi-grid",
            level=getattr(logging, args.log_level.upper(), logging.INFO),
            log_file=os.path.join(self.log_dir, "multi_grid.log"),
            run_id=time.strftime("%m%d-%H%M%S"),
        )
        self.args = args
        self.mode = args.mode
        self.dsn = (args.mysql_dsn or dsn_from_env() or "").strip()
        self.db = MySQLStorage(self.dsn, logger=self.log) if self.dsn else None

        self.children: Dict[str, Dict[str, Any]] = {}
        self.stopping = False
        self.started_at = time.time()
        # 管理器自己的停止标记：`{multi_state.json}.stop`。
        # 网页控制台在 Windows 上不能靠 CTRL_BREAK 通知我们——那个事件会
        # 沿着控制台广播，连控制台自己和同会话的其他进程一起打断。
        # 落一个文件让本进程自己收尾，才是能跨会话/跨容器成立的通道。
        self.stop_path = self.state_path + ".stop"
        self.deadline = (self.started_at + args.seconds) if args.seconds else 0.0

    # ------------------------------------------------------------------ 实例
    def _instances_from_args(self) -> List[Dict[str, str]]:
        """把 --symbols / --markets / --direction 展开成实例列表。"""
        coins = [c.strip().upper() for c in (self.args.symbols or "").split(",") if c.strip()]
        markets = [m.strip().lower() for m in (self.args.markets or "").split(",") if m.strip()]
        bad = [c for c in coins if c not in SUPPORTED_SYMBOLS]
        if bad:
            raise SystemExit(f"不支持的币种：{', '.join(bad)}（可选 {', '.join(SUPPORTED_SYMBOLS)}）")
        bad = [m for m in markets if m not in SUPPORTED_MARKETS]
        if bad:
            raise SystemExit(f"不支持的市场：{', '.join(bad)}（可选 swap/spot）")

        out: List[Dict[str, str]] = []
        for coin in coins:
            for market in markets:
                direction = self.args.direction
                if market == "spot" and direction == "short":
                    # 现货没有借币通道。不是「跳过就算了」，要留痕，
                    # 否则用户会以为「我勾了现货做空，怎么少了一路」。
                    self.log.warning("[跳过] %s 现货不支持做空，跳过", coin)
                    if self.db:
                        self.db.manager_event(
                            "skip", f"{coin} 现货不支持做空，已跳过", "warn")
                    continue
                out.append({"coin": coin, "market": market, "direction": direction})
        return out

    def _instances_from_config(self, path: str) -> List[Dict[str, str]]:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        items = data.get("instances") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise SystemExit("配置文件格式错误：需要 {\"instances\": [...]} 或数组")
        out = []
        for item in items:
            coin = str(item.get("coin") or item.get("symbol") or "").split("/")[0].upper()
            market = str(item.get("market") or "swap").lower()
            direction = str(item.get("direction") or "long").lower()
            if coin not in SUPPORTED_SYMBOLS or market not in SUPPORTED_MARKETS:
                self.log.warning("[跳过] 配置里的实例不受支持：%r", item)
                continue
            if market == "spot" and direction == "short":
                self.log.warning("[跳过] %s 现货不支持做空", coin)
                continue
            out.append({"coin": coin, "market": market, "direction": direction})
        return out

    # ------------------------------------------------------------------ 命令
    def _child_cmd(self, inst: Dict[str, str]) -> Tuple[str, List[str], str, str]:
        """构造一路实例的命令行，返回 (key, argv, state_file, log_path)。"""
        symbol = symbol_of(inst["coin"], inst["market"])
        direction = inst["direction"]
        key = instance_key_of(symbol, direction, self.mode)
        slug = slug_of(symbol, direction, self.mode)
        state_file = os.path.join(self.state_dir, f"state_{slug}.json")
        log_path = os.path.join(self.log_dir, f"multi-{slug}.out")

        a = self.args
        cmd = [
            sys.executable, os.path.join(self.root, "grid_single.py"),
            "--direction", direction,
            "--symbol", symbol,
            "--base-price", "0",           # 0 = 取启动时最新价，绝不照抄示例价
            "--exchange", a.exchange,
            "--grid-pct", f"{a.grid_pct:g}",
            "--down", str(a.down),
            "--up", str(a.up),
            "--notional", f"{a.notional:g}",
            "--max-levels", str(a.max_levels),
            "--interval", f"{a.interval:g}",
            "--stop-loss", f"{a.stop_loss:g}",
            "--state-file", state_file,
            "--instance-key", key,
            "--log-dir", self.log_dir,
            "--log-level", a.log_level,
            "--log-every", str(a.log_every),
            "--quiet",                     # 日志已写文件，控制台留给管理器
        ]
        if inst["market"] == "swap":
            cmd += ["--leverage", str(a.leverage)]
        if a.mode.startswith("sandbox"):
            cmd.append("--sandbox")
        if a.mode.endswith("live"):
            cmd.append("--live")
        if a.proxy:
            cmd += ["--proxy", a.proxy]
        if a.tp_ladder:
            cmd += ["--tp-ladder", a.tp_ladder]
        if a.tp_mode:
            cmd += ["--tp-mode", a.tp_mode]
        # 费率：手填就传下去（同时关掉子进程的自动查询，避免每路多一次请求）；
        # 不填就让子进程各自问交易所——这样现货那几路自动用 0.2%，
        # 合约那几路用 0.05%，不会因为「一路一个费率」写不出来而混用。
        if a.fee_rate:
            cmd += ["--fee-rate", f"{a.fee_rate:g}"]
        elif a.no_fee_auto:
            cmd.append("--no-fee-auto")
        if a.allow_thin_grid:
            cmd.append("--allow-thin-grid")
        if a.tp_mode == "level":
            cmd += ["--tp-level-pct", f"{a.tp_level_pct:g}"]
        if a.tp_mode == "step":
            cmd += ["--tp-step-pct", f"{a.tp_step_pct:g}",
                    "--tp-step-levels", str(a.tp_step_levels)]
        # 闸门监管线必须小于最大档数，否则 GridConfig 直接拒绝启动
        if a.max_levels <= 2:
            cmd.append("--no-gate")
        else:
            trigger = min(30, max(2, a.max_levels // 2))
            cmd += ["--gate-trigger", str(min(trigger, a.max_levels - 1))]
        if self.dsn:
            cmd += ["--mysql-dsn", self.dsn]
        if a.no_mysql:
            cmd.append("--no-mysql")
        return key, cmd, state_file, log_path

    def _spawn(self, inst: Dict[str, str]) -> bool:
        key, cmd, state_file, log_path = self._child_cmd(inst)
        try:
            fh = open(log_path, "a", encoding="utf-8")
        except OSError as exc:
            self.log.error("[启动] 无法写日志 %s: %s", log_path, exc)
            return False
        try:
            # Windows 上必须新建进程组，否则 CTRL_BREAK_EVENT 会发给
            # 管理器自己所在的整组进程（把管理器一起打断）。
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            proc = subprocess.Popen(
                cmd, cwd=self.root, stdout=fh, stderr=subprocess.STDOUT,
                env=os.environ.copy(), creationflags=flags,
            )
        except OSError as exc:
            fh.close()
            self.log.error("[启动] %s 失败: %s", key, exc)
            return False
        fh.close()
        self.children[key] = {
            "key": key,
            "coin": inst["coin"],
            "symbol": symbol_of(inst["coin"], inst["market"]),
            "market": inst["market"],
            "direction": inst["direction"],
            "pid": proc.pid,
            "proc": proc,
            "status": "running",
            "restarts": 0,
            "started_at": time.time(),
            "state_file": state_file,
            "log": log_path,
        }
        self.log.info("[启动] %s pid=%d", key, proc.pid)
        return True

    # ------------------------------------------------------------------ 主循环
    def _reap(self) -> None:
        for key, ch in list(self.children.items()):
            proc: subprocess.Popen = ch["proc"]
            code = proc.poll()
            if code is None:
                continue
            ch["exit_code"] = code
            if self.stopping or code == 0:
                ch["status"] = "stopped"
                self.log.info("[退出] %s code=%s", key, code)
                if self.db:
                    self.db.mark_instance(key, "stopped", f"进程退出 code={code}")
                continue
            # 异常退出：在同一条实例上重启，而不是新建 key。
            # 新建 key 会让数据库里多出一条「历史实例」，看板上的统计被切碎。
            ch["restarts"] += 1
            if ch["restarts"] > MAX_RESTARTS:
                ch["status"] = "error"
                self.log.error("[崩溃] %s code=%s，已连续重启 %d 次，放弃",
                               key, code, ch["restarts"] - 1)
                if self.db:
                    self.db.mark_instance(key, "error", f"连续崩溃，最后 code={code}")
                    self.db.manager_event("error", f"{key} 连续崩溃已放弃", "error")
                continue
            delay = RESTART_BACKOFF[min(ch["restarts"] - 1, len(RESTART_BACKOFF) - 1)]
            ch["status"] = "restarting"
            ch["next_restart"] = time.time() + delay
            self.log.warning("[重启] %s code=%s，%.0fs 后第 %d 次重启",
                             key, code, delay, ch["restarts"])
            if self.db:
                self.db.manager_event("restart", f"{key} 异常退出 code={code}，{delay:.0f}s 后重启", "warn")

    def _restart_due(self) -> None:
        now = time.time()
        for key, ch in list(self.children.items()):
            if ch["status"] != "restarting" or ch.get("next_restart", 0) > now:
                continue
            inst = {"coin": ch["coin"], "market": ch["market"], "direction": ch["direction"]}
            old_restarts = ch["restarts"]
            if self._spawn(inst):
                self.children[key]["restarts"] = old_restarts
            else:
                ch["next_restart"] = now + 30

    def _write_state(self) -> None:
        data = {
            "manager_pid": os.getpid(),
            "started_at": self.started_at,
            "mode": self.mode,
            "exchange": self.args.exchange,
            "deadline": self.deadline,
            "stopping": self.stopping,
            "instances": [
                {k: v for k, v in ch.items() if k != "proc"}
                for ch in self.children.values()
            ],
        }
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_path)
        except OSError as exc:
            self.log.warning("写管理器状态失败: %s", exc)

    def _shutdown(self, reason: str) -> None:
        if self.stopping:
            return
        self.stopping = True
        self.log.warning("[停止] %s，开始停止 %d 路实例", reason, len(self.children))
        procs = [(k, ch) for k, ch in self.children.items() if ch["status"] in ("running", "restarting")]
        # 先落「停止标记」再发信号。Windows 上跨控制台/跨会话的信号经常到不了
        # 子进程（GenerateConsoleCtrlEvent 要求父子共享控制台），而管理器自己
        # 也可能被硬杀——文件是唯一在「无控制台」场景下仍可靠的通道。
        # 子进程每个 tick 检查一次，最迟 poll_interval 秒内退出。
        for key, ch in procs:
            sf = str(ch.get("state_file") or "")
            if not sf:
                continue
            try:
                with open(sf + ".stop", "w", encoding="utf-8") as fh:
                    fh.write(reason)
            except OSError as exc:
                self.log.warning("[停止] %s 写停止标记失败: %s", key, exc)
        for key, ch in procs:
            proc: subprocess.Popen = ch["proc"]
            if proc.poll() is None and os.name != "nt":
                # Windows 上刻意不发 CTRL_BREAK：这个事件沿「控制台」广播，
                # 实测会把控制台里其他 Python 进程（甚至控制台自己）一起打断。
                # 停止标记已经写好，子进程下一个 tick 会自己优雅退出，
                # 超时没走再硬杀。
                try:
                    proc.send_signal(signal.SIGTERM)
                except Exception as exc:
                    self.log.warning("[停止] %s 发信号失败: %s", key, exc)
        deadline = time.time() + 25
        while time.time() < deadline:
            if all(ch["proc"].poll() is not None for _, ch in procs):
                break
            time.sleep(0.5)
        for key, ch in procs:
            proc = ch["proc"]
            if proc.poll() is None:
                self.log.warning("[停止] %s 未在 25s 内退出，强制结束", key)
                try:
                    proc.kill()
                except Exception:
                    pass
            ch["status"] = "stopped"
            if self.db:
                self.db.mark_instance(key, "stopped", reason)
        self._write_state()
        # 自己的停止标记用完就删：留着虽然启动时会被 mtime 判定为「老残留」清掉，
        # 但一个永远存在的 .stop 会让人误以为「这管理器还在等停止」。
        try:
            os.remove(self.stop_path)
        except OSError:
            pass

    def run(self) -> int:
        insts = (self._instances_from_config(self.args.config)
                 if self.args.config else self._instances_from_args())
        if not insts:
            self.log.error("没有任何可启动的实例")
            return 3

        self.log.info("[启动] 模式=%s 交易所=%s 实例数=%d 落库=%s",
                      self.mode, self.args.exchange, len(insts),
                      "开" if self.db and self.db.enabled else "关")
        if self.db:
            self.db.manager_event(
                "start", f"管理器启动：{len(insts)} 路实例，模式 {self.mode}")

        # 顺序拉起，每路之间留 0.6 秒：10 路同时启动会在同一秒打 10 次
        # exchangeInfo，容易被交易所按「突发请求」限频，表现为前几路启动失败。
        ok = 0
        for i, inst in enumerate(insts):
            if i:
                time.sleep(0.6)
            if self._spawn(inst):
                ok += 1
        if not ok:
            self.log.error("全部实例启动失败")
            return 3
        self._write_state()

        # 主线程收信号。管理器自己不抓 SIGUSR1：那是单实例的「一键平仓」，
        # 全局平仓应该走页面，逐路发信号，避免误触把 10 路一起清了。
        def _on_signal(signum, frame):
            self._shutdown(f"收到信号 {signum}")

        for sig_name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is None:      # Windows 没有 SIGHUP，POSIX 没有 SIGBREAK
                continue
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

        last_state = 0.0
        try:
            while not self.stopping:
                time.sleep(REAP_INTERVAL)
                # 停止标记：只看「本进程启动之后写的」，启动前残留的一律清掉，
                # 否则管理器会被上一次运行留下的文件一拉起来就自杀。
                if os.path.exists(self.stop_path):
                    try:
                        fresh = os.path.getmtime(self.stop_path) >= self.started_at - 1.0
                        if not fresh:
                            os.remove(self.stop_path)
                    except OSError:
                        fresh = True     # 读不到就当它是新的，宁可停也不硬扛
                    if fresh:
                        self.log.warning("[停止] 收到停止标记 %s", self.stop_path)
                        break
                self._reap()
                self._restart_due()
                now = time.time()
                if now - last_state >= 5:
                    self._write_state()
                    last_state = now
                # 每一路都结束且没有待重启的，管理器也该退出了：
                # 否则页面显示「管理器运行中」，实际下面一个实例都没有。
                alive = [c for c in self.children.values()
                         if c["status"] in ("running", "restarting")]
                if not alive:
                    self.log.warning("[退出] 所有实例均已结束")
                    break
                if self.deadline and now >= self.deadline:
                    self._shutdown(f"到达 --seconds {self.args.seconds:g}s 自动停止")
                    break
        finally:
            self._shutdown("管理器退出")
            self._write_state()
            if self.db:
                self.db.manager_event("stop", "管理器退出")
                self.db.close()
        return 0


# =============================================================================
# 子命令
# =============================================================================


def _read_state(state_dir: str) -> Dict[str, Any]:
    path = os.path.join(os.path.abspath(state_dir), "multi_state.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:
        return False


def cmd_status(args: argparse.Namespace) -> int:
    data = _read_state(args.state_dir)
    if not data:
        print("没有管理器状态文件（管理器没启动过，或状态目录不对）")
        return 0
    alive = _pid_alive(int(data.get("manager_pid") or 0))
    print(f"管理器 pid={data.get('manager_pid')} "
          f"{'运行中' if alive else '已退出'}  模式={data.get('mode')} "
          f"交易所={data.get('exchange')}")
    print(f"{'实例':34} {'状态':10} {'pid':>7} {'重启':>4}  状态文件")
    for ch in data.get("instances", []):
        print(f"{ch.get('key', ''):34} {ch.get('status', ''):10} "
              f"{str(ch.get('pid', '')):>7} {ch.get('restarts', 0):>4}  "
              f"{os.path.basename(ch.get('state_file', ''))}")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    data = _read_state(args.state_dir)
    if not data:
        print("没有正在运行的管理器")
        return 0
    pids = [int(data.get("manager_pid") or 0)]
    pids += [int(ch.get("pid") or 0) for ch in data.get("instances", [])]
    stopped = 0
    for pid in pids:
        if not _pid_alive(pid):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            stopped += 1
        except Exception as exc:
            print(f"停止 pid={pid} 失败: {exc}")
    print(f"已向 {stopped} 个进程发送 SIGTERM")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="多币种网格实例管理器（SOL/BTC/ETH/HYPE/BNB，合约与现货）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="启动多路实例", formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    run.add_argument("--symbols", default="SOL,BTC,ETH,HYPE,BNB", help="逗号分隔的币种")
    run.add_argument("--markets", default="swap,spot", help="swap=合约, spot=现货")
    run.add_argument("--direction", choices=("long", "short"), default="long")
    run.add_argument("--mode", choices=SUPPORTED_MODES, default="main-dry")
    run.add_argument("--exchange", default="binance")
    run.add_argument("--grid-pct", type=float, default=0.0015,
                     help="格宽（0.0015=0.15%%）；现货那几路要 ≥0.4%%，否则子进程会拒绝启动")
    run.add_argument("--fee-rate", type=float, default=0.0,
                     help="手填 taker 费率；0=每路启动时按交易所真实费率自动取")
    run.add_argument("--no-fee-auto", action="store_true")
    run.add_argument("--allow-thin-grid", action="store_true",
                     help="允许格宽低于往返手续费（每格必赔，仅供对照）")
    run.add_argument("--down", type=int, default=50)
    run.add_argument("--up", type=int, default=50)
    run.add_argument("--notional", type=float, default=20.0)
    run.add_argument("--max-levels", type=int, default=8)
    run.add_argument("--leverage", type=int, default=3)
    run.add_argument("--interval", type=float, default=3.0)
    run.add_argument("--stop-loss", type=float, default=0.15)
    run.add_argument("--tp-ladder", default="")
    run.add_argument("--tp-mode", default="level", choices=("avg", "level", "step"))
    run.add_argument("--tp-level-pct", type=float, default=0.003)
    run.add_argument("--tp-step-pct", type=float, default=0.02)
    run.add_argument("--tp-step-levels", type=int, default=2)
    run.add_argument("--proxy", default="")
    run.add_argument("--mysql-dsn", default="", help="默认读 SOLGRID_MYSQL_DSN")
    run.add_argument("--no-mysql", action="store_true")
    run.add_argument("--config", default="", help="JSON 实例列表，给了就忽略 --symbols/--markets")
    run.add_argument("--seconds", type=float, default=0, help="跑多少秒后自动停，0=一直跑")
    run.add_argument("--state-dir", default="state")
    run.add_argument("--log-dir", default="logs")
    run.add_argument("--log-level", default="INFO")
    run.add_argument("--log-every", type=int, default=20)

    st = sub.add_parser("status", help="查看实例状态")
    st.add_argument("--state-dir", default="state")
    sp = sub.add_parser("stop", help="优雅停止全部实例")
    sp.add_argument("--state-dir", default="state")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    p = build_parser()
    args = p.parse_args(argv)
    if not args.cmd:
        p.print_help()
        return 2
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "stop":
        return cmd_stop(args)

    # 启动前先自己算一次费率门槛。
    # 为什么要在这里算：10 路实例如果格宽不够，会是「10 个子进程各自
    # 打印拒绝原因然后退出」，管理器只能显示「启动后 3 秒全部退出」，
    # 用户看到的是一堆原子化失败。在这里用最贵的那个市场（现货 0.2%）
    # 提前判定一次，一句话说清为什么不让启动。
    markets = [m.strip() for m in str(args.markets).split(",") if m.strip()]
    if not args.allow_thin_grid and not args.fee_rate and markets:
        probe = "SOL/USDT" if "spot" in markets else "SOL/USDT:USDT"
        fees, why = resolve_taker_fees(args.exchange, [probe], proxy=args.proxy or "")
        fee = fees.get(probe)
        if fee:
            level, msg = grid_fee_verdict(args.grid_pct, fee, args.notional)
            if level == "fatal":
                print(f"\n拒绝启动 {args.exchange} {'/'.join(markets)}：{msg}\n"
                      f"（这条判定用的是最贵的市场；合约那几路可能够，"
                      f"但管理器允许混合市场，所以取最严的一档）", file=sys.stderr)
                return 2
            print(f"{why}：单边 {fee * 100:.4f}%，{msg}")
        else:
            print(f"取费率失败（{why}），交给子进程各自判定")

    mgr = MultiManager(args)
    return mgr.run()


if __name__ == "__main__":
    raise SystemExit(main())
