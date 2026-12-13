#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dashboard.py — SOL 网格的网页控制台（零新增依赖，只用标准库）。

功能：
    · 看：当前价、网格档位、持仓明细、已实现/浮动/合计盈亏、开平次数、闸门去化率
    · 看：逐笔成交（时间、开仓价、平仓价、数量、净利）、最近运行日志
    · 做：启动 / 停止机器人（方向、模式、单格金额、最大档数、格宽、杠杆、轮询间隔）

为什么用 http.server 而不是 Flask / FastAPI：
    这套代码的部署前提是「服务器上只有一个 python3 + ccxt」。
    多一个框架就多一份 pip 失败、版本冲突、端口被占的排查成本；
    控制台总共 6 个接口，标准库完全够用，且不引入任何新依赖。

安全模型（单用户，不是多租户）：
    1. 密码只从环境变量 DASH_PASSWORD 或 --password-file 读，代码里没有默认密码；
       没配就拒绝启动。「默认 admin/admin」是最常见的失守方式，这里不给这个机会。
    2. 登录成功发一个 32 字节随机 session id，放 HttpOnly + SameSite=Strict 的
       Cookie，服务端内存保存并设过期时间；同时下发 CSRF token，
       所有写操作必须带 X-CSRF-Token，防止「别的网页偷偷 POST 你的接口」。
    3. 登录失败按 IP 限流（5 次 / 5 分钟）+ 固定 0.4 秒延迟，暴力猜密码不划算。
    4. 默认只监听 127.0.0.1。外网访问请走 SSH 隧道或 nginx + HTTPS；
       直接 --host 0.0.0.0 会让密码以明文 HTTP 传输，启动时会打警告。
    5. 响应头带严格 CSP（禁内联脚本）、nosniff、no-referrer、frame-ancestors none。

注意：控制台本身不碰交易所，下单全部由 grid_single.py 子进程完成。
      它唯一能做的「危险操作」是启停子进程，止损/闸门等风控仍由策略内部负责。

接口一览（全部返回 {"ok": bool, "data"|"error": ...}）：

    GET  /              控制台页面（静态文件，白名单）
    GET  /app.js       前端逻辑
    GET  /style.css    样式
    GET  /api/health   存活探测，不鉴权、不泄漏任何账户信息
    GET  /api/state    页面全部数据（需登录）
    POST /api/login    {"password": "..."} -> 下发 Cookie + csrf
    POST /api/logout   清会话
    POST /api/profile  保存参数但不启动（改完可以先看着，不误触）
    POST /api/control  {"action": "start"|"stop", "params": {...}}

明确不防的情况（写清楚边界，省得给自己虚假的安全感）：
    · 服务器被拿下后的一切：进程内存里有 session，文件里有 API 密钥，本地就是天下无敌。
    · 中间人攻击：裸 HTTP 下密码可以被嗅探。要防就上 TLS（nginx/Cloudflare）并开 --secure-cookie。
    · 内部人：同机同用户的进程可以读 state 文件、可以 kill 交易进程，控制台管不了这个。
    · 弱密码：代码只挡住了 10 位以下，挡不住 "solgrid2026" 这种。密码强度靠你自己。

数据来源三处，互相不覆盖：
    · 状态文件 state/dash_<方向>[_sandbox].json —— 当前持仓、已实现盈亏（策略自己写）
    · 成交账本 <状态文件>.trades.jsonl —— 逐笔历史（策略追加，看板只读尾部）
    · 行情 —— 控制台自己拉公共 ticker，保证「机器人没跑」时页面也有价格
"""

from __future__ import annotations

import argparse
import hashlib
import decimal
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs

from common import (GridConfig, build_levels, format_tp_ladder, parse_tp_ladder,
                    grid_fee_verdict, resolve_taker_fees,
                    pnl_ratio, summarize)
from storage import MySQLReader, mask_dsn

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# Cookie 名带上项目前缀，避免和同一域名下别的服务撞名
# （撞名的表现是「登录成功但一刷新就掉线」，很难查）。
COOKIE_NAME = "sg_sid"
SESSION_TTL_DEFAULT = 12 * 3600      # 12 小时；交易台不需要「记住我一个月」
MAX_BODY_BYTES = 8 * 1024            # 请求体上限，防内存耗尽式探测
LOGIN_MAX_FAILS = 5                  # 同一 IP 在窗口内允许的失败次数
LOGIN_WINDOW_SEC = 300
LOGIN_DELAY_SEC = 0.4                # 失败后固定延迟，拖慢暴力破解
TRADE_LIMIT = 60                     # 页面展示的成交笔数
LOG_TAIL_LINES = 40                  # 页面展示的日志行数
PRICE_REFRESH_SEC = 2.5              # 行情刷新间隔（公共接口，无密钥）
TICKER_REFRESH_SEC = 20              # 五币行情横栏刷新间隔（现货+合约共 10 次 ticker 请求/轮）

STATIC_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}

# 页面允许的模式。名字直接决定了子进程拿哪几个参数，避免「看起来是测试网、
# 实际连了主网」这种事故。
MODES = {
    "sandbox-dry": {"sandbox": True, "live": False, "label": "测试网·模拟盘"},    "sandbox-live": {"sandbox": True, "live": True, "label": "测试网·实盘"},
    "main-dry": {"sandbox": False, "live": False, "label": "主网·模拟盘"},
    # 主网实盘放最后，前端下拉的顺序也是这个——「最危险的那个总在最后」，
    # 手滑选错的概率会低一些。
    "main-live": {"sandbox": False, "live": True, "label": "主网·实盘"},
}

# 回测不是一个「运行模式」：它不启动交易进程，也不产生持仓，
# 只是拿历史 K 线把同一套策略跑一遍。所以不塞进 MODES——
# 否则 start() 里到处都要判断「这个模式起不起进程」，越写越乱。
MODE_BACKTEST = "backtest"

# 工作区文件前缀：左侧导航的三个入口对应三套文件，互不串账。
#   测试网（sandbox-*）-> test_  : profile、状态文件、成交账本
#   K 线回测（backtest）-> K_    : profile、K 线 CSV、回测结果目录
#   主网（main-*）      -> 无前缀: 沿用原来的命名
# 前缀只在「模式」上判定，不依赖前端导航的点击状态，所以静态侧栏也能生效。
WORKSPACE_PREFIX = {"sandbox": "test_", "backtest": "K_"}


def workspace_prefix(mode: Any) -> str:
    m = str(mode or "")
    if m.startswith("sandbox"):
        return WORKSPACE_PREFIX["sandbox"]
    if m == MODE_BACKTEST:
        return WORKSPACE_PREFIX["backtest"]
    return ""


# 页面允许的回测周期与币种。做成白名单而不是自由输入：
# 周期写错（比如 "60m"）时交易所会回一个含糊的 400，用户根本不知道错在哪；
# 币种同理，拼错就是 "market not found"。
BACKTEST_TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d")
COIN_CHOICES = ("SOL", "BTC", "ETH", "HYPE", "BNB", "XRP", "DOGE", "ADA", "SUI", "LTC", "AVAX")

# 多币种并发面板允许勾选的组合。刻意只放这几个：
# 页面上每多一个币种，就是多一路真实持仓，白名单比自由输入安全得多。
MULTI_COINS = ("SOL", "BTC", "ETH", "HYPE", "BNB")
MULTI_MARKETS = ("swap", "spot")
# 顶部行情横栏固定展示这五个币，与多币种白名单同源（改一处即可）
TICKER_COINS = MULTI_COINS
EXCHANGES = ("binance", "okx", "bybit", "gate", "kucoin")

# 页面默认参数。刻意「保守到不像话」：
#   单格 20U、最多 6~8 档 ⇒ 最大敞口 120~160U。
# 默认值是最容易被照抄的东西，所以宁可小；要放大得自己动手改，
# 改的时候会想一下「这一步是不是真的要上」。
# 格宽默认 0.5%（不是回测里的 0.4%）：留一点余量给滑点和手续费，
# 实盘 taker 双边 0.1% 已经吃掉 0.4% 格宽的四分之一。
DEFAULT_PROFILE: Dict[str, Any] = {
    "direction": "long",
    "mode": "sandbox-dry",
    "symbol": "SOL/USDT:USDT",
    # market 决定 symbol 的形态：swap -> "SOL/USDT:USDT"（U 本位永续），
    # spot -> "SOL/USDT"。两者在下单、杠杆、能否做空上完全不同，
    # 所以页面把它做成显式开关，而不是让用户自己拼冒号。
    "market": "swap",
    # 交易所。默认币安，但国内/部分云机房直连币安会返回 451，
    # 换成 gate / okx 只需要改这一项（下单接口由 ccxt 统一，代码不用动）。
    "exchange": "binance",
    # 多币种并发面板勾选了哪些币种/市场（逗号分隔），只用于记住上次选择
    "multi_symbols": "SOL,BTC,ETH,HYPE,BNB",
    "multi_markets": "swap,spot",
    "base_price": 0.0,     # 0 = 启动时自动取最新价
    # 0.0015 = 0.15%：合约 taker 0.05% 下每格净赚 0.05%（单格 20U = +0.01U）。
    # 换成现货（taker 0.20%）时这个值会被门槛拦下，页面提示里会给出该填多少。
    "grid_pct": 0.0015,
    "grid_down": 50,
    "grid_up": 50,
    "notional": 20.0,
    "max_levels": 8,
    "leverage": 3,
    "interval": 3.0,
    "stop_loss": 0.15,
    # 分段止盈："5:30,10:30,15:100" = 整体浮盈 5% 减 30%、10% 再减 30%、15% 清空
    "tp_ladder": "",
    # 止盈口径。页面只暴露「分段止盈」这一个输入框，口径由这里决定：
    #   填了 tp_ladder -> 用 avg（按整体浮盈率分档，语义和输入框一致）
    #   留空          -> 用 level（逐档 0.3%，每笔盈亏可单独算清）
    # 两种口径在代码里互斥（level 会接管「涨一格卖一格」），所以必须二选一。
    "tp_mode": "level",
    "tp_level_pct": 0.003,
    "proxy": "",
    "hedge_mode": False,
    # 回测参数（只在模式=backtest 时用）
    "bt_timeframe": "1h",
    "bt_limit": 1500,
}


def mode_of(profile: Dict[str, Any]) -> Dict[str, Any]:
    """取模式对应的运行参数；profile 里存着 backtest 时退回「测试网·模拟盘」。

    为什么必须兜住：回测模式会被写进 profile 保存下来，下次控制台启动时
    App.__init__ 要按模式建行情连接。直接 MODES[profile["mode"]] 在那种
    情况下会抛 KeyError —— 表现为「页面打不开」，而且日志里只有一行堆栈，
    用户根本想不到是自己上次点了回测。界面停在一个不存在的模式上，
    按最保守的「测试网模拟盘」处理，永远比崩掉强。
    """
    return MODES.get(str(profile.get("mode") or ""), MODES["sandbox-dry"])


class ApiError(Exception):
    """带 HTTP 状态码的业务错误。抛出后由 handler 统一转成 JSON。

    为什么不用内置的 ValueError/KeyError 直接往外抛：
        handler 需要区分「用户输入错了（400/422）」和「我们自己的 bug（500）」。
        混在一起的话，要么把 500 也当成用户错（掩盖了 bug），
        要么把参数错误也回 500（前端只能显示「服务器错误」，无法提示怎么改）。
    """

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def read_json(path: str) -> Dict[str, Any]:
    """读 JSON 文件，任何异常都返回空字典。

    控制台是「观测工具」，不能因为状态文件正在被原子替换、
    或者被手工改坏，就让整个页面 500。
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def jsonable(value: Any) -> Any:
    """把 MySQL 返回的 Decimal / datetime 转成 JSON 能序列化的类型。

    为什么必须转：pymysql 默认把 DECIMAL 读成 decimal.Decimal、
    DATETIME 读成 datetime.datetime，json.dumps 遇到它们会直接抛
    "Object of type Decimal is not JSON serializable"——表现为页面 500，
    但日志里只有一行堆栈，很难联想到是数据库类型问题。
    """
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return value


def write_json_atomic(path: str, data: Dict[str, Any]) -> None:
    """原子写：临时文件 + os.replace，避免半截 JSON。

    这个文件存的是「上次用的参数」，被并发写坏的后果只是页面填了个默认值，
    但用原子写几乎不花成本，就不留这个坑。
    （真正的交易状态文件由策略侧 StateStore 原子写，那边坏了才是大事。）
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# 交易所真实费率（页面提示 + 启动前门槛判定共用）
# ---------------------------------------------------------------------------

# {exchange: {"swap": 0.0005, "spot": 0.0020, "ts": 12.3, "error": ""}}
# 进程级缓存：费率一天之内不会变，而页面每次打开都要用，
# 不缓存的话每进一次控制台就发两次 load_markets，纯属浪费且更容易被限频。
_FEE_CACHE: Dict[str, Dict[str, Any]] = {}
_FEE_TTL = 3600.0


# 失败结果的缓存时长。成功缓存 1 小时（费率一天不变），
# 失败只缓存 60 秒：既要避免「交易所连不上时每次刷新页面都等 8 秒」，
# 又不能把一次网络抖动记成一小时——恢复之后页面该立刻恢复。
_FEE_FAIL_TTL = 60.0


def fees_for(exchange: str, proxy: str = "", force: bool = False) -> Dict[str, Any]:
    """取一个交易所的现货/合约 taker 费率。

    两个市场一起查（一次 load_markets）：页面上的「市场」下拉随时会切，
    只查当前那个的话，用户切过去的瞬间看到的是上一个市场的门槛，
    正好在这一秒点启动，判定就是错的。
    """
    now = time.time()
    cached = _FEE_CACHE.get(exchange)
    if cached and not force:
        ok = bool(cached.get("swap") or cached.get("spot"))
        ttl = _FEE_TTL if ok else _FEE_FAIL_TTL
        if now - cached.get("ts", 0) < ttl:
            return cached

    fees, src = resolve_taker_fees(exchange, ["SOL/USDT:USDT", "SOL/USDT"], proxy=proxy)
    swap, spot = fees.get("SOL/USDT:USDT"), fees.get("SOL/USDT")
    info: Dict[str, Any] = {
        "exchange": exchange,
        "swap": swap,
        "spot": spot,
        "ts": now,
        "error": "" if (swap or spot) else src,
    }
    _FEE_CACHE[exchange] = info
    return info


def fee_gate_error(exchange: str, markets: List[str], grid_pct: float,
                   notional: float, proxy: str = "",
                   hint: str = "") -> Optional[str]:
    """启动前按真实费率判一次格宽，返回给用户看的错误文案。

    返回 None 表示「可以启动」——注意也包括「费率没取到」这种情况：
    那时子进程自己还会再判一次（它一定能拿到或明确降级），
    控制台不该因为一次网络抖动就把启动挡掉。
    """
    info = fees_for(exchange, proxy)
    worst = None
    for market in markets:
        fee = info.get(market)
        if not fee:
            continue
        # 网页上不显示 --allow-thin-grid 那一行：页面没有这个开关
        level, msg = grid_fee_verdict(grid_pct, fee, notional, show_cli_hint=False)
        if level == "fatal":
            worst = (market, fee, msg)
            break
    if not worst:
        return None
    market, fee, msg = worst
    label = "现货" if market == "spot" else "合约"
    tail = f"\n  请把「格宽」改到建议值{hint}" if hint else ""
    return (f"{msg}\n\n"
            f"  当前：{exchange} {label}，taker {fee * 100:.3f}%，"
            f"格宽 {grid_pct * 100:.3f}%{tail}")


def tail_lines(path: str, count: int, max_bytes: int = 128 * 1024) -> List[str]:
    """读文件最后 count 行，只倒着读 max_bytes，不把整个日志加载进内存。

    日志可能已经几十 MB（RotatingFileHandler 单个文件上限 10MB），
    每次刷新都全读一遍既慢又浪费 IO。
    """
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()          # 丢掉被截断的半行
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = [ln.rstrip() for ln in raw.splitlines() if ln.strip()]
    return lines[-count:]


def tail_jsonl(path: str, count: int) -> List[Dict[str, Any]]:
    """读 JSONL 账本最后 count 条，损坏的行直接跳过。

    跳过而不是报错：账本是用 O_APPEND 写的，进程被 kill -9 时最后一行
    可能只有半截 JSON。这一行本身没价值（成交已经记在状态文件里），
    但它不该让整个成交列表打不开。
    """
    out: List[Dict[str, Any]] = []
    for line in tail_lines(path, count):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    out.reverse()                      # 新的在前，页面不用再排
    return out


def _trailing_json(text: str) -> Optional[Dict[str, Any]]:
    """从子进程输出里找最后一个 JSON 对象。

    为什么要「从后往前找」而不是把整段输出当成 JSON：
        ccxt 偶尔会往 stdout 打警告，日志也可能漏进来。
        要求整段是 JSON 会在那种情况下把「平仓成功」误判成失败，
        而平仓这种事误判的代价是用户以为没平，又点一次。
    """
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                return obj
    return None


def pid_alive(pid: int) -> bool:
    """判断 pid 是否还活着。

    这里有个跨平台的坑必须说清楚：
        Windows 上 os.kill(pid, 0) 不是「探测」，它会真的调 TerminateProcess
        把进程杀掉（Python 文档里写得很含糊）。所以 Windows 分支改走
        OpenProcess，宁可多写几行也不能用 os.kill 去「检查」。
    """
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - 生产环境是 Linux
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)                # 信号 0 = 只做权限/存在性检查
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                    # 存在但不属于当前用户


def clamp_text(value: Any, limit: int) -> str:
    """把外部字符串裁到指定长度，去掉换行等控制字符。

    用于写日志/回显的地方：一段超长或带换行的输入能把日志刷乱，
    也能在终端里伪造出「看起来像另一条日志」的行。
    """
    text = str(value or "").replace("\n", " ").replace("\r", " ")
    return text[:limit]


def num(value: Any, lo: float, hi: float, name: str) -> float:
    """把前端传来的数字转成 float 并做范围检查。

    前端校验只是体验，后端必须再校验一遍：任何人都能直接 curl 接口，
    一个 max_levels=100000 就够把账户打穿。
    """
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise ApiError(f"{name} 必须是数字")
    if x < lo or x > hi:
        raise ApiError(f"{name} 必须在 {lo} ~ {hi} 之间")
    return x


# ---------------------------------------------------------------------------
# 认证与限流
# ---------------------------------------------------------------------------


class Auth:
    """单用户密码 + 内存 session + 登录限流。

    为什么 session 放内存而不是签名 Cookie：
        Cookie 里只放随机 id，权限完全由服务端决定，退出登录能立即失效；
        签名方案要在 Cookie 里放过期时间，服务重启后旧 Cookie 依然有效，
        想「踢掉所有会话」只能换密钥。
        代价是重启后需要重新登录——对交易台来说这反而是好事。
    """

    def __init__(self, password: str, ttl: int, secure_cookie: bool):
        # 只存摘要，进程内存里也不留明文密码（被 dump 时少泄一层）
        self._digest = hashlib.sha256(password.encode("utf-8")).digest()
        self.ttl = ttl
        self.secure_cookie = secure_cookie
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._fails: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    # -- 密码 --
    def check_password(self, candidate: str) -> bool:
        """常数时间比较，避免通过响应时间猜出密码前缀。

        先各自 sha256 再比较，是为了让比较的两个值长度固定：
        hmac.compare_digest 对长度不等的输入会提前返回，
        直接用明文比较仍会泄漏「长度对不对」这一位信息。
        """
        digest = hashlib.sha256(candidate.encode("utf-8")).digest()
        return hmac.compare_digest(digest, self._digest)

    # -- 限流 --
    def too_many_fails(self, ip: str) -> bool:
        """该 IP 在窗口内是否已经失败太多次。

        限流的目的是「让在线爆破不划算」，不是防 DDoS。
        真正的 DDoS 交给前面的 nginx/防火墙，这里只管密码猜测。
        """
        now = time.time()
        with self._lock:
            hist = [t for t in self._fails.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
            self._fails[ip] = hist
            return len(hist) >= LOGIN_MAX_FAILS

    def record_fail(self, ip: str) -> None:
        """记一次失败。只按 IP 计数，不按账号——本系统只有一个账号，按 IP 才有意义。"""
        with self._lock:
            self._fails.setdefault(ip, []).append(time.time())

    def clear_fails(self, ip: str) -> None:
        """登录成功后清空该 IP 的失败记录，避免「输错几次后一直被锁」。"""
        with self._lock:
            self._fails.pop(ip, None)

    # -- 会话 --
    def new_session(self) -> Tuple[str, str]:
        """新建会话，返回 (cookie 里的 token, 给前端用的 csrf)。

        token 与 csrf 分开的两个随机值：
            token 在 HttpOnly Cookie 里，JS 读不到（防 XSS 偷走）；
            csrf 只出现在响应体和请求头里，跨站页面拿不到（防 CSRF）。
            如果把两者合成一个，任一泄露都会同时失去两层保护。
        """
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_locked()
            self._sessions[token] = {"csrf": csrf, "exp": time.time() + self.ttl}
        return token, csrf

    def get_session(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        """取会话，顺手做过期判断（惰性清理，不依赖后台定时任务）。"""
        if not token:
            return None
        with self._lock:
            sess = self._sessions.get(token)
            if not sess:
                return None
            if sess["exp"] < time.time():
                self._sessions.pop(token, None)
                return None
            return sess

    def drop_session(self, token: Optional[str]) -> None:
        """退出登录：从服务端删除，Cookie 里那个 id 立刻变成废纸。"""
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def _prune_locked(self) -> None:
        """顺手清理过期会话，避免长期运行时字典无限增长。"""
        now = time.time()
        for tok in [t for t, s in self._sessions.items() if s["exp"] < now]:
            self._sessions.pop(tok, None)


# ---------------------------------------------------------------------------
# 进程控制
# ---------------------------------------------------------------------------


class BotController:
    """启动 / 停止 grid_single.py 子进程，并维护「上次用的参数」。

    为什么用子进程而不是在控制台里开线程跑策略：
        1) 策略里有 signal.signal，非主线程注册会抛 ValueError；
        2) 策略崩了（未捕获异常）不会带崩控制台，页面还能打开看日志；
        3) 进程边界让「停止」变成一件确定的事：发 SIGTERM、等它落盘、再确认退出。
           线程版只能靠一个 stop 标志，卡在某个网络请求里就永远停不下来。

    设计取舍：控制台只管「一个进程、一个方向」。
        多空同时跑需要两套状态文件、两套日志、两个进程的启停按钮，
        页面复杂度翻倍而收益有限；真要双跑，就开两个控制台实例换端口。
    """

    def __init__(self, root: str, state_dir: str, log_dir: str, mysql_dsn: str = ""):
        """root 用来定位 grid_single.py；state/log 目录不存在会自动建。

        所有路径都转成绝对路径：子进程的 cwd 是 root，
        如果这里传相对路径，日志会落到「root 下的相对路径」，
        而写 pid 文件时又按控制台的 cwd 解析，两边对不上就会出现
        「日志写到了别的目录、页面永远显示没有日志」。
        """
        self.root = os.path.abspath(root)
        self.state_dir = os.path.abspath(state_dir)
        self.log_dir = os.path.abspath(log_dir)
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.log_dir, exist_ok=True)
        self.pid_path = os.path.join(self.state_dir, "dashboard_bot.json")
        self.proc: Optional[subprocess.Popen] = None
        self.started_at: Optional[float] = None
        self._child_log = ""
        self._levels_cache: Dict[Tuple[Any, ...], List[float]] = {}
        # profile 可能散落在三套前缀里，取最近改过的那份作为当前工作区。
        self.profile_path = self._detect_profile_path()
        self.profile = self._load_profile()
        self._sync_profile_path()

        # ---- 多币种并发 ----
        # 管理器是一个独立进程（multi_grid.py），它再拉起 N 个策略子进程。
        # 控制台只负责「起/停管理器」，单个实例的生死由管理器巡检。
        self.multi_proc: Optional[subprocess.Popen] = None
        self.multi_pid_path = os.path.join(self.state_dir, "multi_manager.json")
        self.multi_state_path = os.path.join(self.state_dir, "multi_state.json")
        self.multi_log = os.path.join(self.log_dir, "multi_grid.console.log")

        # MySQL DSN：命令行 > 环境变量。存密码的优先级设计见 storage.py。
        self.mysql_dsn = (mysql_dsn or os.getenv("SOLGRID_MYSQL_DSN", "") or "").strip()

    # -- 工作区 / 参数 --
    def _detect_profile_path(self) -> str:
        """从三套前缀里挑最近修改的 profile 作为当前工作区。

        这样做的原因：侧栏目前是静态的，没有「切换工作区」的接口。
        用户改了哪份配置，哪份就是当前工作区；比另设一个状态文件简单，
        也不会出现「页面显示测试网、实际读主网配置」的两套真相。
        """
        best: Optional[Tuple[float, str]] = None
        for prefix in ("", "test_", "K_"):
            path = os.path.join(self.state_dir, prefix + "dashboard_profile.json")
            if not os.path.isfile(path):
                continue
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if best is None or mtime > best[0]:
                best = (mtime, path)
        return best[1] if best else os.path.join(self.state_dir, "dashboard_profile.json")

    def _sync_profile_path(self) -> None:
        """把 profile_path 切到当前模式对应的前缀文件；目标不存在时初始化一份。

        切到新工作区时直接写当前参数，而不是复制另一套前缀的文件——
        两套模式的格宽/档数常常差很多，复制过来等于把错误参数带进新环境。
        """
        target = os.path.join(
            self.state_dir, workspace_prefix(self.profile.get("mode")) + "dashboard_profile.json")
        if target != self.profile_path and not os.path.isfile(target):
            write_json_atomic(target, self.profile)
        self.profile_path = target

    def _persist_profile(self) -> None:
        """统一落盘入口：前缀随 mode 变化，避免某个调用点漏改路径。"""
        self._sync_profile_path()
        write_json_atomic(self.profile_path, self.profile)

    @staticmethod
    def _migrate_state(legacy: str, target: str) -> None:
        """首次用新前缀时，把旧状态文件和成交账本复制过去（旧文件保留）。

        只复制、不删除：万一前缀规则判断错了，旧账本还在，随时能退回去。
        """
        if legacy == target or os.path.isfile(target):
            return
        for suffix in ("", ".trades.jsonl"):
            src, dst = legacy + suffix, target + suffix
            if os.path.isfile(src) and not os.path.isfile(dst):
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    pass

    def _load_profile(self) -> Dict[str, Any]:
        saved = read_json(self.profile_path)
        prof = dict(DEFAULT_PROFILE)
        # 只接受认识的键，且类型必须对得上；防止手改文件塞进一个字符串型数字
        # 在后面的 num() 里炸出 500
        for key, default in DEFAULT_PROFILE.items():
            if key not in saved:
                continue
            val = saved[key]
            if isinstance(default, bool):
                prof[key] = bool(val)
            elif isinstance(default, int):
                # 档数 / 杠杆 / 回测根数是整数语义：JSON 里写成 40.0 也能救回来，
                # 但必须落成 int。曾经一律 float() 化，结果 range(40.0) 抛
                # TypeError("'float' object cannot be interpreted as an integer")，
                # 页面整个 /api/state 变 500，看起来像「控制台挂了」。
                try:
                    prof[key] = int(float(val))
                except (TypeError, ValueError):
                    continue
            elif isinstance(default, float):
                try:
                    prof[key] = float(val)
                except (TypeError, ValueError):
                    continue
            else:
                prof[key] = str(val)
        return prof

    def save_profile(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """合并并落盘参数。

        允许「先改参数不启动」：很多人习惯先调好格宽再按下启动，
        如果参数只能随启动一起提交，改一次就得启一次，很容易误启动。
        """
        clean = self._validate(patch, partial=True)
        self.profile.update(clean)
        self._persist_profile()
        return self.profile

    def _validate(self, raw: Dict[str, Any], partial: bool = False) -> Dict[str, Any]:
        """把前端参数洗成可信值。宁可报错，也不要「悄悄用默认值」。"""
        out: Dict[str, Any] = {}
        base = dict(self.profile) if partial else dict(DEFAULT_PROFILE)
        merged = {**base, **(raw or {})}

        direction = str(merged.get("direction", "long")).lower()
        if direction not in ("long", "short"):
            raise ApiError("direction 只能是 long / short")
        out["direction"] = direction

        # 市场类型先定，再拿它去规范化 symbol。
        # 反过来的话会出现「market=spot 但 symbol 带冒号」这种自相矛盾的组合，
        # 最后跑到交易所那里才报 market not found，而页面看不出来错在哪。
        market = str(merged.get("market", "swap")).lower()
        if market not in ("swap", "spot"):
            raise ApiError("market 只能是 swap（合约）/ spot（现货）")
        out["market"] = market

        # 交易所白名单。只允许 ccxt 里这几个 id：写错一个字母的话
        # 子进程会在 ccxt 内部抛 AttributeError，页面只看到「启动后立即退出」。
        exchange = str(merged.get("exchange", "binance")).lower()
        if exchange not in EXCHANGES:
            raise ApiError(f"exchange 只能是 {', '.join(EXCHANGES)}")
        out["exchange"] = exchange

        # 多币种并发：两个逗号分隔的字符串，逐个去白名单校验。
        # 保存的是「用户的勾选」，不是「正在跑的实例」——实例状态在数据库里，
        # 两者分开才不会出现「取消勾选就把正在跑的实例偷偷改掉」这种事。
        coins = [c.strip().upper() for c in str(merged.get("multi_symbols") or "").split(",") if c.strip()]
        bad_coins = [c for c in coins if c not in MULTI_COINS]
        if bad_coins:
            raise ApiError(f"多币种面板不支持：{', '.join(bad_coins)}（可选 {', '.join(MULTI_COINS)}）")
        out["multi_symbols"] = ",".join(coins) or DEFAULT_PROFILE["multi_symbols"]

        markets = [m.strip().lower() for m in str(merged.get("multi_markets") or "").split(",") if m.strip()]
        bad_markets = [m for m in markets if m not in MULTI_MARKETS]
        if bad_markets:
            raise ApiError(f"市场只能是 swap / spot，收到：{', '.join(bad_markets)}")
        out["multi_markets"] = ",".join(markets) or DEFAULT_PROFILE["multi_markets"]

        # 现货没有借币做空通道。这里拦住，而不是等到 grid_single 启动失败——
        # 启动失败时用户只看到「机器人未运行」，得翻日志才知道原因。
        if market == "spot" and direction == "short":
            raise ApiError("现货不能做空：方向请改为做多，或把市场切回合约")

        symbol = str(merged.get("symbol", "SOL/USDT:USDT")).strip().upper()
        if not symbol or len(symbol) > 40 or any(c in symbol for c in " ;|&$`\n"):
            # 符号会被拼进命令行，这里挡住注入类输入（虽然用的是 argv 数组，
            # 但仍然要防止「填一个奇怪符号去探测接口」）
            raise ApiError("symbol 非法")
        base_symbol = symbol.split(":")[0].strip()
        if "/" not in base_symbol:
            # 只填 "BTC" 也接受，自动补成 BTC/USDT：
            # 页面的币种框就是一个代号输入框，用户不会每次都想敲 "/USDT"。
            # 但 "BT C"、"BTC-USDT" 这种就得拒掉，否则会把畸形符号传进命令行。
            if re.fullmatch(r"[A-Z0-9]{2,12}", base_symbol):
                base_symbol = f"{base_symbol}/USDT"
            else:
                raise ApiError("symbol 形如 SOL/USDT（合约会自动补成 SOL/USDT:USDT）")
        # 统一成 ccxt 的规范形态：现货 SOL/USDT，合约 SOL/USDT:USDT
        out["symbol"] = base_symbol if market == "spot" else f"{base_symbol}:USDT"

        mode = str(merged.get("mode", "sandbox-dry"))
        if mode != MODE_BACKTEST and mode not in MODES:
            raise ApiError(f"mode 只能是 {', '.join(list(MODES) + [MODE_BACKTEST])}")
        out["mode"] = mode

        # 分段止盈：解析一次，既做校验也做规范化。
        # 回填给页面的永远是「解析后再格式化」的版本，
        # 用户看到的字符串和真正执行的规则是同一份，不会出现「写着 5:30 实际跑了别的」。
        ladder_text = str(merged.get("tp_ladder", "") or "").strip()
        try:
            out["tp_ladder"] = format_tp_ladder(parse_tp_ladder(ladder_text))
        except ValueError as exc:
            raise ApiError(f"分段止盈格式错误：{exc}")

        # 止盈口径只能二选一（level 会接管「涨一格卖一格」）：
        #   填了分段止盈 -> avg，语义和输入框「整体浮盈 x% 减 y%」完全一致；
        #   留空       -> level，每档单独 0.3%，每笔盈亏能单独算清。
        # 不让页面再放一个「口径」下拉：三个口径的差别用一句话说不清，
        # 多一个下拉就是多一个选错的机会。
        out["tp_mode"] = "avg" if out["tp_ladder"] else "level"
        out["tp_level_pct"] = num(
            merged.get("tp_level_pct", DEFAULT_PROFILE["tp_level_pct"]),
            0.0005, 0.2, "tp_level_pct")

        out["bt_timeframe"] = str(merged.get("bt_timeframe", "1h"))
        if out["bt_timeframe"] not in BACKTEST_TIMEFRAMES:
            raise ApiError(f"回测周期只能是 {', '.join(BACKTEST_TIMEFRAMES)}")
        out["bt_limit"] = int(num(merged.get("bt_limit", 1500), 100, 5000, "bt_limit"))

        out["base_price"] = num(merged.get("base_price", 0), 0, 1e7, "base_price")
        out["grid_pct"] = num(merged.get("grid_pct", 0.005), 0.0005, 0.2, "grid_pct")
        out["grid_down"] = int(num(merged.get("grid_down", 50), 1, 300, "grid_down"))
        out["grid_up"] = int(num(merged.get("grid_up", 50), 1, 300, "grid_up"))
        out["notional"] = num(merged.get("notional", 20), 5, 10000, "notional")
        out["max_levels"] = int(num(merged.get("max_levels", 8), 1, 200, "max_levels"))
        out["leverage"] = int(num(merged.get("leverage", 3), 1, 20, "leverage"))
        out["interval"] = num(merged.get("interval", 3), 1, 120, "interval")
        out["stop_loss"] = num(merged.get("stop_loss", 0.15), 0.01, 0.9, "stop_loss")
        out["hedge_mode"] = bool(merged.get("hedge_mode", False))

        proxy = str(merged.get("proxy", "") or "").strip()
        if proxy and not proxy.startswith(("http://", "https://", "socks")):
            raise ApiError("proxy 必须以 http:// / https:// / socks 开头")
        out["proxy"] = proxy
        return out

    # -- 路径 --
    def state_file(self, direction: str, sandbox: bool, symbol: Optional[str] = None) -> str:
        """账本路径。文件名里带「标的 + 方向 + 环境」三个维度。

        为什么必须带标的：以前只有方向和环境，SOL 换成 BTC 之后，
        页面会把 SOL 的持仓当成 BTC 的显示出来，机器人启动时还会
        把那份 state 当成自己的仓位继续管——一个账户两套仓位，账目必乱。
        """
        sym = (symbol or self.profile.get("symbol") or "SOL/USDT:USDT")
        slug = re.sub(r"[^A-Za-z0-9]", "", sym) or "SYM"
        suffix = "_sandbox" if sandbox else ""
        name = f"dash_{slug}_{direction}{suffix}.json"
        legacy = os.path.join(self.state_dir, name)
        prefix = WORKSPACE_PREFIX["sandbox"] if sandbox else ""
        target = os.path.join(self.state_dir, prefix + name)
        self._migrate_state(legacy, target)
        return target

    @staticmethod
    def _read_since(path: str, offset: int, max_bytes: int = 16 * 1024) -> List[str]:
        """读 offset 之后新增的日志行。

        为什么要按 offset 读：子进程的日志是 append 模式，同一文件里躺着
        上几次运行的记录。启动失败时如果直接 tail，很容易把上一次的报错
        当成本次原因展示给用户。
        """
        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                raw = fh.read(max_bytes)
        except OSError:
            return []
        return [ln.rstrip() for ln in raw.decode("utf-8", errors="replace").splitlines() if ln.strip()]

    # -- 启停 --
    def status(self) -> Dict[str, Any]:
        """返回运行状态。会「收养」上次由本控制台启动、但控制台重启过的进程。"""
        if self.proc is not None and self.proc.poll() is None:
            return {
                "running": True,
                "pid": self.proc.pid,
                "started_at": self.started_at,
                "adopted": False,
                "child_log": self._child_log,
            }
        if self.proc is not None and self.proc.poll() is not None:
            # 子进程自己退出了（止损停机、异常崩溃），回收僵尸并清空句柄
            self.proc = None

        info = read_json(self.pid_path)
        pid = int(info.get("pid") or 0)
        if pid and pid_alive(pid):
            self.started_at = float(info.get("started_at") or 0)
            self._child_log = str(info.get("child_log") or "")
            return {
                "running": True,
                "pid": pid,
                "started_at": self.started_at,
                "adopted": True,
                "child_log": self._child_log,
            }
        return {"running": False, "pid": None, "started_at": None,
                "adopted": False, "child_log": self._child_log}

    def start(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """按参数启动子进程，返回 pid / 状态文件 / 子进程日志路径。

        参数一条条显式传，不用「拼一个参数字符串再 split」：
            argv 数组不会被 shell 解释，代理地址里带 & 或空格也不会被拆开。
        """
        st = self.status()
        if st["running"]:
            raise ApiError("机器人已经在运行，请先停止", 409)

        prof = self._validate(raw, partial=True)
        if prof["mode"] == MODE_BACKTEST:
            # 回测走 /api/backtest，不落在这里。两个入口分开是为了让
            # 「跑一次历史数据」和「占着账户仓位跑实盘」在代码层面就没有交集。
            raise ApiError("回测模式请用「运行回测」按钮，不会启动交易进程")

        # 格宽门槛：拿交易所真实费率判，不拿 profile 里的估算值。
        # 放在启动前而不是只靠子进程拒绝，是为了把「为什么不让启动」
        # 直接显示在页面上——子进程的拒绝只写在自己的日志里，
        # 用户看到的是「点了启动没反应」，然后得去翻日志才知道原因。
        gate = fee_gate_error(prof["exchange"], [prof["market"]],
                              prof["grid_pct"], prof["notional"], prof["proxy"],
                              hint="后再启动")
        if gate:
            raise ApiError(gate, 400)

        self.profile.update(prof)
        self._persist_profile()

        mode = mode_of(prof)
        state_file = self.state_file(prof["direction"], mode["sandbox"], prof["symbol"])
        # 状态文件沿用 CLI 的默认命名规则之外再显式指定，
        # 这样页面上的「账本」和命令行跑的不会是同一份，互不踩踏。
        cmd = [
            sys.executable, os.path.join(self.root, "grid_single.py"),
            "--direction", prof["direction"],
            "--symbol", prof["symbol"],
            "--exchange", prof["exchange"],
            "--base-price", f"{prof['base_price']:g}",
            "--grid-pct", f"{prof['grid_pct']:g}",
            "--down", str(int(prof["grid_down"])),
            "--up", str(int(prof["grid_up"])),
            "--notional", f"{prof['notional']:g}",
            "--max-levels", str(int(prof["max_levels"])),
            "--interval", f"{prof['interval']:g}",
            "--stop-loss", f"{prof['stop_loss']:g}",
            "--state-file", state_file,
            "--log-dir", self.log_dir,
            "--log-level", "INFO",
            "--log-every", "20",
            "--tp-mode", prof["tp_mode"],
        ]
        # level 口径必须把触发线一起传下去：子进程的默认值也是 0.3%，
        # 但页面上将来要能改这个数，传下去才不会出现「页面写 0.5%、实际跑 0.3%」。
        if prof["tp_mode"] == "level":
            cmd += ["--tp-level-pct", f"{prof['tp_level_pct']:g}"]
        # 现货不传杠杆：传了会被 grid_single 忽略，但日志里出现「杠杆=3」
        # 会让人以为现货也在用杠杆，对账时容易怀疑人生。
        if prof["market"] != "spot":
            cmd += ["--leverage", str(int(prof["leverage"]))]
        if prof["tp_ladder"]:
            cmd += ["--tp-ladder", prof["tp_ladder"]]
        if mode["sandbox"]:
            cmd.append("--sandbox")
        if mode["live"]:
            cmd.append("--live")
        if prof["proxy"]:
            cmd += ["--proxy", prof["proxy"]]
        if prof["hedge_mode"] and prof["market"] != "spot":
            cmd.append("--hedge-mode")

        # 单实例也落库：MySQL 不是只服务多币种面板，
        # 单跑一路时同样要能在库里查到成交历史和净值曲线。
        if self.mysql_dsn:
            cmd += ["--mysql-dsn", self.mysql_dsn]

        # 闸门监管线必须小于最大档数，否则 GridConfig 会直接拒绝启动
        # （「硬上限还没来得及生效，闸门就永远轮不到」）。
        # 页面只暴露「最大档数」，所以这里按比例推一个监管线：
        # 小仓位（6 档）→ 3 档就开始管；大仓位（60 档）→ 回到默认的 30 档。
        max_levels = int(prof["max_levels"])
        if max_levels <= 2:
            cmd.append("--no-gate")     # 1~2 档没有「平衡」可言，闸门只会碍事
        else:
            trigger = min(30, max(2, max_levels // 2))
            cmd += ["--gate-trigger", str(min(trigger, max_levels - 1))]

        # 子进程的 stdout/stderr 全量重定向到文件：
        # 控制台进程重启不会带走交易日志，也不会因为管道缓冲区满而卡住子进程。
        log_name = f"dashboard_bot_{prof['direction']}.log"
        log_path = os.path.join(self.log_dir, log_name)
        try:
            offset = os.path.getsize(log_path)     # 记下旧日志长度，只读本次新增
        except OSError:
            offset = 0
        try:
            fh = open(log_path, "a", encoding="utf-8")
        except OSError as exc:
            raise ApiError(f"无法写日志文件 {log_path}: {exc}", 500)
        try:
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            self.proc = subprocess.Popen(
                cmd, cwd=self.root, stdout=fh, stderr=subprocess.STDOUT,
                env=os.environ.copy(), creationflags=flags,
            )
        except OSError as exc:
            fh.close()
            raise ApiError(f"启动失败: {exc}", 500)
        # 父进程不再需要这个文件描述符；子进程已继承
        fh.close()

        # 启动后短暂观察：参数非法、连不上交易所、没设密钥这类问题会在
        # 1 秒内直接退出。如果不看这一眼，页面上只看到「没运行」，
        # 用户得自己去翻日志才知道为什么——这是最容易被抱怨的体验。
        time.sleep(1.2)
        if self.proc.poll() is not None:
            code = self.proc.returncode
            self.proc = None
            detail = "\n".join(self._read_since(log_path, offset)[-5:])
            raise ApiError(f"进程启动后立即退出（code={code}）：\n{detail}", 500)

        self.started_at = time.time()
        self._child_log = log_path
        write_json_atomic(self.pid_path, {
            "pid": self.proc.pid,
            "started_at": self.started_at,
            "profile": prof,
            "state_file": state_file,
            "child_log": log_path,
        })
        return {"pid": self.proc.pid, "state_file": state_file, "child_log": log_path}

    def _write_stop_flag(self, state_file: Any) -> bool:
        """给某个实例落一个停止标记文件，让它自己优雅退出。

        为什么除了信号还要这一条：Windows 上 CTRL_BREAK 只在父子共享控制台时
        才到得了子进程。控制台输出被重定向、由计划任务/SSH/容器拉起时经常
        发不到，结果只能硬杀——最后一次落盘和汇总就丢了。
        子进程每个 tick 检查一次（grid_single._stop_by_flag），这条通道
        在所有平台、所有启动方式下都成立。
        """
        path = str(state_file or "").strip()
        if not path:
            return False
        try:
            with open(path + ".stop", "w", encoding="utf-8") as fh:
                fh.write("dash-stop")
            return True
        except OSError as exc:
            sys.stderr.write(f"[dash] 写停止标记失败 {path}.stop: {exc}\n")
            return False

    def stop(self, timeout: float = 20.0) -> Dict[str, Any]:
        """优雅停止：先 SIGTERM（策略会打完汇总再退），超时才强杀。

        为什么必须给策略留时间：它收到 SIGTERM 后要「先落盘、打印汇总、停监控线程」。
        直接 SIGKILL 会让「已下单、未记账」的那一笔丢掉，重启后账目对不齐。
        """
        st = self.status()
        if not st["running"]:
            return {"stopped": False, "reason": "未在运行"}

        pid = int(st["pid"] or 0)
        # 先落停止标记再发信号：Windows 上 CTRL_BREAK 要求父子共享控制台，
        # 控制台输出被重定向、由计划任务/SSH 拉起时经常发不到，只能硬杀，
        # 最后一次落盘就丢了。子进程每个 tick 检查这个文件，各平台都成立。
        info = read_json(self.pid_path)
        self._write_stop_flag(info.get("state_file"))
        if self.proc is not None and self.proc.poll() is None:
            try:
                if os.name == "nt":
                    # Windows 不发 CTRL_BREAK：这个事件是沿「控制台」广播的，
                    # 实测会把同一控制台里的其他 python 进程一起打断
                    # （包括控制台自己和用户终端里跑着的东西）。
                    # 停止标记已经在上面写好，子进程下一个 tick 会自己退。
                    pass
                else:
                    self.proc.send_signal(signal.SIGTERM)
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.proc = None
        elif st["adopted"] and pid:
            # 收养的进程没有 Popen 句柄。Windows 上 os.kill(SIGTERM) 就是硬杀，
            # 所以先靠上面写的停止标记让它自己退，超时才硬杀。
            if os.name != "nt":
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            deadline = time.time() + timeout
            while time.time() < deadline and pid_alive(pid):
                time.sleep(0.3)
            if pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
                except OSError:
                    pass

        try:
            os.unlink(self.pid_path)
        except OSError:
            pass
        return {"stopped": True, "pid": pid}

    # -- 一键平仓 --
    def flatten(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """把所有持仓按市价平掉。两条路径自动分派：

            机器人活着 -> 发 SIGUSR1，让交易进程自己平（账目、交易所、状态文件
                          三者由同一个进程写，天然一致）
            机器人已死 -> 调 flatten.py，按状态文件直接平（崩溃后的残仓没人管，
                          这时候发信号等于对着空气喊）

        为什么控制台不直接读 state 去平仓：
            机器人运行时，状态文件归它所有。控制台再改一遍就是两个写者，
            成交记录会互相覆盖——原子替换只能保证「文件不写坏」，
            保证不了「两次修改都不丢」。
        """
        prof = self._validate(raw, partial=True)
        self.profile.update(prof)
        self._persist_profile()

        st = self.status()
        if st["running"]:
            pid = int(st["pid"] or 0)
            if not pid:
                raise ApiError("进程状态异常：running=True 但拿不到 pid", 500)
            if os.name == "nt":
                raise ApiError("Windows 不支持信号式平仓，请先停止机器人再平仓", 501)
            try:
                os.kill(pid, signal.SIGUSR1)
            except OSError as exc:
                raise ApiError(f"发送平仓信号失败: {exc}", 500)
            return {
                "path": "signal",
                "pid": pid,
                "msg": "已通知机器人平仓，约 1~3 秒生效（机器人继续运行）",
            }

        mode = mode_of(prof)
        state_path = self.state_file(prof["direction"], mode["sandbox"], prof["symbol"])
        if not os.path.exists(state_path):
            raise ApiError("没有找到状态文件，说明这个组合从来没有跑过，无仓可平", 404)
        state = read_json(state_path)
        if not (state.get("positions") or {}):
            return {"path": "script", "closed": 0, "msg": "状态文件里没有持仓，无需平仓"}

        cmd = [
            sys.executable, os.path.join(self.root, "flatten.py"),
            "--state-file", state_path,
            "--symbol", prof["symbol"],
            "--direction", prof["direction"],
            "--log-dir", self.log_dir,
        ]
        if mode["sandbox"]:
            cmd.append("--sandbox")
        if mode["live"]:
            cmd.append("--live")
        if prof["proxy"]:
            cmd += ["--proxy", prof["proxy"]]
        if prof["hedge_mode"] and prof["market"] != "spot":
            cmd.append("--hedge-mode")

        try:
            proc = subprocess.run(cmd, cwd=self.root, capture_output=True,
                                  text=True, timeout=90)
        except subprocess.TimeoutExpired:
            raise ApiError("平仓脚本超时（90 秒），请查看 logs/ 下的日志", 504)
        except OSError as exc:
            raise ApiError(f"无法启动平仓脚本: {exc}", 500)

        result = _trailing_json(proc.stdout)
        if not result:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
            raise ApiError("平仓脚本没有返回结果：" + " | ".join(detail), 500)
        if not result.get("ok"):
            raise ApiError(str(result.get("error") or "平仓失败"), 502)

        result["path"] = "script"
        result["msg"] = f"已平掉 {result.get('closed', 0)} 档"
        return result

    # -- 回测 --
    def run_backtest(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """跑一次历史 K 线回测。耗时可能几十秒，所以接口是同步但前端要转圈。"""
        prof = self._validate(raw, partial=True)
        self.profile.update(prof)
        self._persist_profile()

        # 延迟导入：只有真的点回测时才需要 ccxt
        from backtest_runner import run_backtest as _run
        try:
            return _run(self.root, prof)
        except RuntimeError as exc:
            raise ApiError(str(exc), 502)

    # -- 多币种并发（一个管理器 + N 个子进程） --
    def multi_status(self) -> Dict[str, Any]:
        """管理器是否在跑。以「进程真的活着」为准，不信状态文件里的自述。

        状态文件只用来拿实例列表：管理器被杀掉时文件还留在磁盘上，
        里面的 manager_pid 会变成僵尸数字，必须用 pid_alive 复核。
        """
        data = read_json(self.multi_state_path)
        pid = int(data.get("manager_pid") or 0)
        running = False
        if self.multi_proc is not None and self.multi_proc.poll() is None:
            running, pid = True, self.multi_proc.pid
        elif pid and pid_alive(pid):
            running = True
        elif self.multi_proc is not None:
            self.multi_proc = None      # 回收已经退出的句柄
        return {
            "running": running,
            "pid": pid if running else None,
            "mode": str(data.get("mode") or ""),
            "started_at": data.get("started_at"),
            "stopping": bool(data.get("stopping")),
            "instances": data.get("instances") or [],
        }

    def start_multi(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """按勾选的币种/市场拉起管理器。

        管理器内部会为每个组合生成独立的 state 文件、日志文件和
        instance_key，控制台不参与单路的启停——那是管理器的事。
        """
        st = self.multi_status()
        if st["running"]:
            raise ApiError("多币种管理器已在运行，请先停止", 409)

        prof = self._validate(raw, partial=True)
        if prof["mode"] == MODE_BACKTEST:
            raise ApiError("回测模式不能启动并发实例，请选择真实行情模式")
        coins = [c for c in prof["multi_symbols"].split(",") if c]
        markets = [m for m in prof["multi_markets"].split(",") if m]
        if not coins or not markets:
            raise ApiError("至少勾选一个币种和一个市场")

        # 现货 + 做空是无效组合。这里直接拦下来比「启动了 10 路只起来 5 路」清楚：
        # 管理器会跳过并写事件，但用户当时在页面上看不到那行日志。
        if prof["direction"] == "short" and "spot" in markets:
            markets = ["swap"] if "swap" in markets else []
            if not markets:
                raise ApiError("现货不能做空：请勾选合约，或把方向改成做多")

        # 混合市场取「最贵的那一档」判定：现货 0.20% 的往返成本是
        # 合约 0.05% 的 4 倍，同一套格宽不可能两边都满足。
        # 所以这里严格按最贵市场卡——想跑合约就跑合约，
        # 别让「勾了现货」变成 5 路必亏的隐患。
        gate = fee_gate_error(prof["exchange"], markets, prof["grid_pct"],
                              prof["notional"], prof["proxy"],
                              hint="，或只勾合约（现货费率是合约的 4 倍）")
        if gate:
            raise ApiError(gate, 400)

        self.profile.update(prof)
        self._persist_profile()
        mode = mode_of(prof)

        cmd = [
            sys.executable, os.path.join(self.root, "multi_grid.py"), "run",
            "--symbols", ",".join(coins),
            "--markets", ",".join(markets),
            "--direction", prof["direction"],
            "--mode", prof["mode"],
            "--exchange", prof["exchange"],
            "--grid-pct", f"{prof['grid_pct']:g}",
            "--down", str(int(prof["grid_down"])),
            "--up", str(int(prof["grid_up"])),
            "--notional", f"{prof['notional']:g}",
            "--max-levels", str(int(prof["max_levels"])),
            "--leverage", str(int(prof["leverage"])),
            "--interval", f"{prof['interval']:g}",
            "--stop-loss", f"{prof['stop_loss']:g}",
            "--state-dir", self.state_dir,
            "--log-dir", self.log_dir,
            "--log-level", "INFO",
            "--tp-mode", prof["tp_mode"],
        ]
        if prof["tp_mode"] == "level":
            cmd += ["--tp-level-pct", f"{prof['tp_level_pct']:g}"]
        if prof["tp_ladder"]:
            cmd += ["--tp-ladder", prof["tp_ladder"]]
        if prof["proxy"]:
            cmd += ["--proxy", prof["proxy"]]
        if self.mysql_dsn:
            cmd += ["--mysql-dsn", self.mysql_dsn]

        try:
            fh = open(self.multi_log, "a", encoding="utf-8")
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            self.multi_proc = subprocess.Popen(
                cmd, cwd=self.root, stdout=fh, stderr=subprocess.STDOUT,
                env=os.environ.copy(), creationflags=flags,
            )
            fh.close()
        except OSError as exc:
            raise ApiError(f"启动多币种管理器失败: {exc}", 500)

        # 和单实例一样观察一眼：币种拼错、交易所连不上会在 2 秒内退出。
        # 管理器自己会把「起不来」写进日志，但页面需要一个明确失败。
        time.sleep(2.0)
        if self.multi_proc.poll() is not None:
            code = self.multi_proc.returncode
            self.multi_proc = None
            detail = "\n".join(tail_lines(self.multi_log, 8))
            raise ApiError(f"管理器启动后立即退出（code={code}）：\n{detail}", 500)

        write_json_atomic(self.multi_pid_path, {
            "pid": self.multi_proc.pid,
            "started_at": time.time(),
            "params": prof,
        })
        return {
            "pid": self.multi_proc.pid,
            "expected": len(coins) * len(markets),
            "mode": prof["mode"],
            "mode_label": mode["label"] if prof["mode"] in MODES else prof["mode"],
            "log": self.multi_log,
        }

    def _sweep_multi_children(self, timeout: float = 15.0) -> List[int]:
        """补刀：管理器已经不在了，但它拉起的子进程还活着。

        为什么必须在控制台这一层做（真实踩过）：
            管理器若被硬杀（任务管理器结束进程、SSH 断线、容器重启），
            _shutdown 根本来不及跑，10 路子进程会继续挂单。
            这时页面显示「管理器未运行」，用户以为停了，实际还在交易——
            「假停止」比「停不掉」危险得多。
        pid 来源是 multi_state.json（管理器每 5 秒写一次），先 CTRL_BREAK
        让子进程自己平仓落库，超时再硬杀。管理器自己还活着时直接返回，
        不抢它的活。
        """
        path = os.path.join(self.state_dir, "multi_state.json")
        state = read_json(path) or {}
        manager_pid = int(state.get("manager_pid") or 0)
        if manager_pid and pid_alive(manager_pid):
            return []
        victims: List[int] = []
        flags: List[str] = []
        for ch in state.get("instances") or []:
            try:
                pid = int(ch.get("pid") or 0)
            except (TypeError, ValueError):
                continue
            if pid and pid_alive(pid):
                victims.append(pid)
                sf = str(ch.get("state_file") or "")
                if sf:
                    flags.append(sf + ".stop")
        if not victims:
            return []
        sys.stderr.write(f"[dash] 发现 {len(victims)} 个孤儿实例进程，开始停止: {victims}\n")
        # 文件标记先写：无控制台会话里信号到不了子进程，只有文件一定生效。
        for path in flags:
            try:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("orphan-sweep")
            except OSError:
                pass
        for pid in victims:
            try:
                if os.name == "nt":
                    os.kill(pid, signal.CTRL_BREAK_EVENT)
                else:
                    os.kill(pid, signal.SIGTERM)
            except (OSError, ValueError):
                pass
        deadline = time.time() + timeout
        while time.time() < deadline and any(pid_alive(p) for p in victims):
            time.sleep(0.5)
        for pid in victims:
            if pid_alive(pid):
                # 还不走就只能硬杀。状态可能有半帧没落库，但「还在下单」
                # 比「少一条状态」代价大得多。
                try:
                    os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
                except (OSError, ValueError):
                    pass
        sys.stderr.write(f"[dash] 孤儿实例处理完毕: {victims}\n")
        return victims

    def stop_multi(self, timeout: float = 40.0) -> Dict[str, Any]:
        """停管理器，由它负责逐路优雅退出。

        为什么给 40 秒：管理器要依次给 10 路发 SIGTERM，再等它们各自
        打完汇总、落盘。10 路并行通常 3~5 秒，但交易所卡住时会更久。
        收尾一律过一次孤儿清扫：管理器「已经挂了」和「刚发完信号」这两种
        情况下都可能留下还活着的子进程。
        """
        st = self.multi_status()
        if not st["running"]:
            swept = self._sweep_multi_children()
            if swept:
                return {"stopped": True, "swept": swept,
                        "reason": "管理器不在运行，已停止遗留的实例进程"}
            return {"stopped": False, "reason": "多币种管理器未在运行"}

        pid = int(st["pid"] or 0)
        # 管理器自己的停止标记：它在巡检循环里看这个文件，收到就逐路发标记收尾。
        # Windows 上不发 CTRL_BREAK（会沿控制台广播，误伤同一控制台的其他进程）。
        try:
            with open(os.path.join(self.state_dir, "multi_state.json") + ".stop",
                      "w", encoding="utf-8") as fh:
                fh.write("dash-stop")
        except OSError:
            pass
        if self.multi_proc is not None and self.multi_proc.poll() is None:
            try:
                if os.name != "nt":
                    self.multi_proc.send_signal(signal.SIGTERM)
                self.multi_proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.multi_proc.kill()
            self.multi_proc = None
        elif pid:
            # 收养的进程（重启过控制台）：靠上面的标记让它自己收尾，
            # adoted 情况下等一会儿还没走再硬杀。
            deadline = time.time() + timeout
            while time.time() < deadline and pid_alive(pid):
                time.sleep(0.5)
            if pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        swept = self._sweep_multi_children()
        return {"stopped": True, "pid": pid, "swept": swept}

    # -- 数据 --
    def levels_for(self, prof: Dict[str, Any], base: float) -> List[float]:
        """按当前参数算档位，带缓存。

        缓存的意义：页面每 2.5 秒拉一次，如果每次都新建 GridConfig，
        构造函数的「格宽相对手续费太薄」告警会把控制台日志刷满。
        """
        key = (round(base, 8), prof["grid_pct"], prof["grid_down"], prof["grid_up"],
               prof["max_levels"], prof["direction"])
        if key in self._levels_cache:
            return self._levels_cache[key]
        # int() 兜底：GridConfig 内部会用 range(档数)，传 float 会直接抛
        # TypeError。_load_profile 已经保证是 int，这里是第二道防线——
        # 页面一个 500 排查起来比这里多写两次 int() 贵得多。
        cfg = GridConfig(
            symbol=prof["symbol"],
            direction=prof["direction"],
            base_price=base,
            grid_pct=prof["grid_pct"],
            grid_count_down=int(prof["grid_down"]),
            grid_count_up=int(prof["grid_up"]),
            order_notional=prof["notional"],
            max_open_levels=int(prof["max_levels"]),
            monitor_enabled=False,   # 纯展示用，不需要闸门参数的自洽校验
            monitor_thread=False,
            log_dir="",
        )
        levels = build_levels(cfg)
        if len(self._levels_cache) > 32:   # 简单容量控制，避免长期运行膨胀
            self._levels_cache.clear()
        self._levels_cache[key] = levels
        return levels


# ---------------------------------------------------------------------------
# 行情（只读公共接口）
# ---------------------------------------------------------------------------


class PriceFeed:
    """后台线程拉最新价。

    为什么不复用子进程的日志价格：
        子进程可能没在跑（页面闲置时也要显示当前价），
        而且日志解析一行一个格式，改日志就断。
    这里只调公共 ticker 接口，不需要密钥，失败就保留上一个值并标记 stale。
    """

    def __init__(self, symbol: str, sandbox: bool,
                 exchange: str = "binance", proxy: str = ""):
        self.symbol = symbol
        self.sandbox = sandbox
        # 行情必须跟页面的交易所/代理走。曾经只按 symbol+sandbox 建客户端，
        # GridConfig 的 exchange 默认值是 binance —— 用户在页面选了 gate，
        # 子进程连 gate 下单，页面却拿 binance 的价算档位预览；在封了币安
        # 主网的机器上更直接变成「价格永远是 0 / stale」。
        self.exchange = exchange
        self.proxy = proxy
        self._ex = None
        self._last = 0.0
        self._ts = 0.0
        self._error = ""
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="price", daemon=True)

    def start(self) -> None:
        """启动后台线程。daemon=True：主进程退出时不阻塞（否则 Ctrl+C 要等 2.5 秒）。"""
        self._thread.start()

    def stop(self) -> None:
        """通知线程退出。用 Event 而不是 flag + sleep，是为了让退出立刻生效。"""
        self._stop.set()

    def set_target(self, symbol: str, sandbox: bool,
                   exchange: str = "binance", proxy: str = "") -> None:
        """切换标的/环境/交易所/代理后重建客户端。

        只置空 _ex，真正的重建放在线程里做：这里被 HTTP 线程调用，
        如果同步去 load_markets，一次请求会被卡几秒，页面就像死了一样。
        交易所和代理也必须参与比较，否则只改交易所时客户端不会重建，
        页面会一直拿旧交易所的价格（且不会报 stale，因为旧所还能连上）。
        """
        with self._lock:
            if (symbol != self.symbol or sandbox != self.sandbox
                    or exchange != self.exchange or proxy != self.proxy):
                self.symbol = symbol
                self.sandbox = sandbox
                self.exchange = exchange
                self.proxy = proxy
                self._ex = None

    def snapshot(self) -> Dict[str, Any]:
        """返回一份价格快照。

        stale 的判定给 15 秒：轮询间隔 2.5 秒，连续丢 6 次才认为「行情不新鲜」。
        太敏感会在网络抖动时频繁误报，太迟钝又会让页面拿着旧价格显示浮盈。
        """
        with self._lock:
            return {
                "last": self._last,
                "ts": self._ts,
                "error": self._error,
                "stale": bool(self._last and time.time() - self._ts > 15),
            }

    def _client(self):
        """懒创建 ccxt 客户端；失败后 _loop 会把它置空，下一轮重试。"""
        if self._ex is None:
            from common import build_ccxt_client, load_markets_cached, market_type_of
            cfg = GridConfig(symbol=self.symbol, sandbox=self.sandbox,
                             exchange=self.exchange, proxy=self.proxy,
                             monitor_enabled=False, monitor_thread=False, log_dir="")
            ex = build_ccxt_client(cfg)
            # fetch_ticker 会触发 ccxt 自动 load_markets（5~13 秒），换币种或
            # 换交易所时页面会长时间显示 stale。灌入磁盘缓存后只剩一次 ticker
            # 请求，和子进程启动用的是同一份 cache/ 文件。
            load_markets_cached(ex, exchange_id=self.exchange, sandbox=self.sandbox,
                                market_type=market_type_of(self.symbol))
            self._ex = ex
        return self._ex

    def _loop(self) -> None:
        """行情循环。任何异常都不允许杀掉线程——页面长期开着，网络必然抖。"""
        while not self._stop.is_set():
            try:
                ex = self._client()
                ticker = ex.fetch_ticker(self.symbol)
                last = float(ticker.get("last") or 0)
                if last > 0:
                    with self._lock:
                        self._last = last
                        self._ts = time.time()
                        self._error = ""
            except Exception as exc:            # 网络抖动是常态，不退出线程
                with self._lock:
                    self._error = f"{type(exc).__name__}: {exc}"
                    self._ex = None             # 下一轮重建（可能是代理挂了）
            self._stop.wait(PRICE_REFRESH_SEC)


class TickerBoard:
    """顶部五币行情横栏。

    和 PriceFeed 分开的理由：PriceFeed 每 2.5 秒只取「当前标的」一个价，
    横栏要 5 个价，不能把 5 次请求塞进页面每 2 秒一次的 /api/state 里
    （限频 + 每次 GET 卡几秒）。这里单独一个后台线程按 TICKER_REFRESH_SEC
    秒取一轮，
    GET /api/tickers 只读内存快照，代价是一个常数。

    现货 / 合约两套行情一次抓齐存在内存里，页面上方点「现货」「合约」只是
    切本地视图，不需要重新请求交易所，也不用等下一轮刷新。
    """

    def __init__(self, exchange: str, sandbox: bool, proxy: str = ""):
        self.exchange = exchange
        self.sandbox = sandbox
        self.proxy = proxy
        self._ex = None
        self._markets: Dict[str, List[Dict[str, Any]]] = {"spot": [], "swap": []}
        self._rows: List[Dict[str, Any]] = []
        self._ts = 0.0
        self._error = ""
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="tickers", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def set_target(self, exchange: str, sandbox: bool, proxy: str = "") -> None:
        """页面换了交易所/环境/代理就重建客户端，逻辑同 PriceFeed.set_target。"""
        with self._lock:
            if (exchange != self.exchange or sandbox != self.sandbox
                    or proxy != self.proxy):
                self.exchange, self.sandbox, self.proxy = exchange, sandbox, proxy
                self._ex = None

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "markets": {k: list(v) for k, v in self._markets.items()},
                "rows": list(self._rows),   # 兼容旧前端：合约优先的混合视图
                "ts": self._ts,
                "error": self._error,
                "stale": bool(self._rows and time.time() - self._ts > 90),
            }

    def _client(self):
        if self._ex is None:
            from common import build_ccxt_client, load_markets_cached, market_type_of
            anchor = TICKER_COINS[0] + "/USDT:USDT"
            cfg = GridConfig(symbol=anchor, sandbox=self.sandbox,
                             exchange=self.exchange, proxy=self.proxy,
                             monitor_enabled=False, monitor_thread=False, log_dir="")
            ex = build_ccxt_client(cfg)
            load_markets_cached(ex, exchange_id=self.exchange, sandbox=self.sandbox,
                                market_type=market_type_of(anchor))
            self._ex = ex
        return self._ex

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                ex = self._client()
                markets: Dict[str, List[Dict[str, Any]]] = {"spot": [], "swap": []}
                failed = []
                # 现货与合约各取一份，互不做兜底：切换口径时展示的必须是真行情。
                # 测试网有些市场取不到（例如 gate testnet 的 HYPE 现货会回
                # INVALID_PARAM_VALUE），所以每个「币 × 市场」单独容错。
                for coin in TICKER_COINS:
                    for mkt, symbol in (("spot", coin + "/USDT"),
                                        ("swap", coin + "/USDT:USDT")):
                        if symbol not in ex.markets:
                            continue
                        try:
                            ticker = ex.fetch_ticker(symbol)
                        except Exception:
                            failed.append(coin + "/" + mkt)
                            continue
                        last = float(ticker.get("last") or 0)
                        pct = ticker.get("percentage")
                        if pct is None:
                            op = float(ticker.get("open") or 0)
                            pct = ((last - op) / op * 100) if op else 0.0
                        markets[mkt].append({"coin": coin, "symbol": symbol,
                                             "market": mkt, "last": round(last, 6),
                                             "pct": round(float(pct or 0), 3)})
                # 兼容旧前端：rows 仍是「合约优先、现货兜底」的混合视图
                by_coin = {r["coin"]: r for r in markets["spot"]}
                by_coin.update({r["coin"]: r for r in markets["swap"]})
                rows = [by_coin[c] for c in TICKER_COINS if c in by_coin]
                with self._lock:
                    self._markets, self._rows, self._ts = markets, rows, time.time()
                    self._error = ("部分行情不可用：" + ",".join(failed)) if failed else ""
            except Exception as exc:            # 网络抖动不能杀线程，保留上一轮数据
                with self._lock:
                    self._error = f"{type(exc).__name__}: {exc}"
                    self._ex = None
            self._stop.wait(TICKER_REFRESH_SEC)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    """所有路由手写。路径白名单 + 只认 JSON，不做任何目录映射。"""

    server_version = "solgrid-dash"       # 不暴露 Python 版本
    sys_version = ""
    protocol_version = "HTTP/1.1"         # 允许 keep-alive，少开 TCP

    # -- 基础设施 --
    @property
    def ctx(self) -> "App":
        return self.server.app             # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        # 默认实现会把完整 URL（含 query）打进 stderr；这里只保留方法与路径，
        # 避免以后不小心把 token 之类的敏感信息写进日志。
        sys.stderr.write(f"[dash] {self.command} {self.path.split('?')[0]}\n")

    def _client_ip(self) -> str:
        """限流用的客户端 IP。

        不信任 X-Forwarded-For：没有反向代理时它可被伪造，
        限流会被「每个请求换一个 IP」绕过。真要放在 nginx 后面，
        应该由 nginx 覆盖这个头，并在这里显式信任。
        """
        return self.client_address[0] if self.client_address else "?"

    def _send(self, status: int, body: bytes, ctype: str,
              extra: Optional[Dict[str, str]] = None) -> None:
        """统一的响应出口：所有安全头都在这里加，避免某个接口漏掉。"""
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        # 严格 CSP：脚本只能来自本站文件，禁内联、禁 eval、禁外部 CDN。
        # 这样即使某天有人在日志里注入了 <script>，也执行不了。
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'",
        )
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        # 浏览器在响应发完前就断开（刷新、切页、超时取消）属于正常现象：
        # 不捕获的话 socketserver 会打整段 traceback，把真正的错误淹掉。
        try:
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            sys.stderr.write(
                f"[dash] 客户端提前断开 {self.command} {self.path}: "
                f"{exc.__class__.__name__}\n")

    def _json(self, data: Any, status: int = 200,
              extra: Optional[Dict[str, str]] = None) -> None:
        """JSON 响应。ensure_ascii=False 让中文在浏览器里可读（调试时直接 curl 就能看）。"""
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra)

    def _error(self, status: int, message: str) -> None:
        """错误响应。

        message 是给用户看的，不能带堆栈：堆栈里有绝对路径和内部结构，
        只写服务端 stderr（journalctl 里能看到）。
        """
        self._json({"ok": False, "error": message}, status)

    def _cookie_token(self) -> Optional[str]:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE_NAME:
                return value
        return None

    def _read_json_body(self) -> Dict[str, Any]:
        """读请求体：限制长度 + 必须是 JSON 对象。

        限制 Content-Type 是为了挡住「跨站表单提交」（form 只能发
        application/x-www-form-urlencoded / multipart / text/plain），
        配合 SameSite=Strict 形成双保险。
        """
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError("Content-Type 必须是 application/json", 415)
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ApiError("请求体过大", 413)
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError("请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise ApiError("请求体必须是 JSON 对象")
        return data

    def _require_session(self) -> Dict[str, Any]:
        """取会话，没有就抛 401。返回的 dict 里带 csrf，供写操作比对。"""
        sess = self.ctx.auth.get_session(self._cookie_token())
        if not sess:
            raise ApiError("未登录或会话已过期", 401)
        return sess

    # -- 静态资源 --
    def _serve_static(self, name: str) -> None:
        """只服务白名单里的三个文件。

        本函数不接受用户拼接出来的路径：name 只能是 "index.html" / "app.js" /
        "style.css"（调用处写死）。这样就不存在 ../ 穿越的可能，
        也不需要再写一次路径规范化的校验。
        """
        path = os.path.join(self.ctx.web_dir, name)
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            self._error(404, "not found")
            return
        self._send(200, body, STATIC_TYPES[name])

    # -- GET --
    def do_GET(self) -> None:  # noqa: N802  (标准库要求的方法名)
        """所有 GET 路由。

        path 先按 ? 切掉 query：这些接口都不接受查询参数，
        带着 query 来的一律当成普通路径处理（不影响安全，但少一类输入）。
        """
        path = self.path.split("?")[0]
        try:
            if path in ("/", "/index.html"):
                self._serve_static("index.html")
            elif path == "/app.js":
                self._serve_static("app.js")
            elif path == "/style.css":
                self._serve_static("style.css")
            elif path == "/api/health":
                # 健康检查不鉴权，只返回存活事实，不泄漏任何账户信息
                self._json({"ok": True})
            elif path == "/api/state":
                sess = self._require_session()
                snap = self.ctx.snapshot()
                # csrf 原本只在登录响应里下发；页面 F5 之后前端内存清空，
                # 之后所有写操作都会 403。这里对已鉴权的会话补发一次，
                # Cookie 是 SameSite=Strict + HttpOnly，跨站页面依然读不到。
                snap["csrf"] = sess["csrf"]
                self._json({"ok": True, "data": snap})
            elif path == "/api/multi":
                self._require_session()
                self._json({"ok": True, "data": self.ctx.multi()})
            elif path == "/api/tickers":
                # 五币行情横栏：只返回内存快照，不发网络请求；
                # 交易所/环境跟着当前 profile 走，与子进程保持一致。
                self._require_session()
                prof = self.ctx.bot.profile
                self.ctx.tickers.set_target(prof["exchange"], mode_of(prof)["sandbox"],
                                            str(prof.get("proxy") or ""))
                self._json({"ok": True, "data": self.ctx.tickers.snapshot()})
            elif path == "/api/fees":
                # 页面用它显示「往返手续费 / 每笔净收益 / 安全倍数」。
                # 唯一带查询参数的接口：交易所是用户在下拉里选的。
                self._require_session()
                query = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                exchange = str((query.get("exchange") or [""])[0] or "").strip()
                if exchange not in EXCHANGES:
                    raise ApiError(f"不支持的交易所：{exchange or '(空)'}")
                proxy = str(self.ctx.bot.profile.get("proxy") or "")
                self._json({"ok": True, "data": fees_for(exchange, proxy)})
            else:
                self._error(404, "not found")
        except ApiError as exc:
            self._error(exc.status, exc.message)
        except Exception as exc:            # 兜底：别把 traceback 吐给浏览器
            sys.stderr.write(f"[dash] GET {path} 失败: {exc!r}\n")
            self._error(500, "服务器内部错误")

    # -- POST --
    def do_POST(self) -> None:  # noqa: N802
        """所有写操作。

        顺序刻意固定为：读体 -> 登录例外 -> 校验会话 -> 校验 CSRF -> 执行。
        先鉴权后解析业务参数，任何未授权请求都不会走到「解析参数」那一步。
        """
        path = self.path.split("?")[0]
        try:
            body = self._read_json_body()

            if path == "/api/login":
                self._handle_login(body)
                return

            sess = self._require_session()
            if path == "/api/logout":
                self.ctx.auth.drop_session(self._cookie_token())
                self._json({"ok": True}, extra={
                    "Set-Cookie": self._cookie("", 0)})
                return

            # 所有写操作都要 CSRF token：Cookie 是浏览器自动带的，
            # 只有「页面里的 JS 主动加的头」才能证明请求来自本站页面。
            if not hmac.compare_digest(str(self.headers.get("X-CSRF-Token") or ""),
                                       str(sess["csrf"])):
                raise ApiError("CSRF token 校验失败", 403)

            if path == "/api/control":
                action = str(body.get("action") or "")
                if action == "start":
                    self._json({"ok": True, "data": self.ctx.bot.start(body.get("params") or {})})
                    return
                if action == "stop":
                    self._json({"ok": True, "data": self.ctx.bot.stop()})
                    return
                raise ApiError("action 只能是 start / stop")
            if path == "/api/multi/control":
                action = str(body.get("action") or "")
                if action == "start":
                    self._json({"ok": True, "data": self.ctx.bot.start_multi(body.get("params") or {})})
                    return
                if action == "stop":
                    self._json({"ok": True, "data": self.ctx.bot.stop_multi()})
                    return
                raise ApiError("action 只能是 start / stop")
            if path == "/api/profile":
                self._json({"ok": True, "data": self.ctx.bot.save_profile(body.get("params") or {})})
                return
            if path == "/api/flatten":
                # 二次确认写进协议而不是只在前端弹窗：
                # 前端弹窗挡不住脚本/误触，服务端拿到 confirm 才算数。
                if str(body.get("confirm") or "") != "FLATTEN":
                    raise ApiError("一键平仓需要二次确认（confirm=FLATTEN）")
                data = self.ctx.bot.flatten(body.get("params") or {})
                self._json({"ok": True, "data": data})
                return
            if path == "/api/backtest":
                data = self.ctx.bot.run_backtest(body.get("params") or {})
                self._json({"ok": True, "data": data})
                return
            self._error(404, "not found")
        except ApiError as exc:
            self._error(exc.status, exc.message)
        except Exception as exc:
            sys.stderr.write(f"[dash] POST {path} 失败: {exc!r}\n")
            self._error(500, "服务器内部错误")

    def _handle_login(self, body: Dict[str, Any]) -> None:
        """登录：限流 -> 校验 -> 发 Cookie。

        失败时统一回「密码错误」，不区分「没这个用户 / 密码不对」——
        虽然本系统只有一个用户，但保持这个习惯：错误信息越少，攻击者越难试探。
        """
        ip = self._client_ip()
        if self.ctx.auth.too_many_fails(ip):
            raise ApiError("失败次数过多，请 5 分钟后再试", 429)
        password = str(body.get("password") or "")
        if not self.ctx.auth.check_password(password):
            self.ctx.auth.record_fail(ip)
            sys.stderr.write(f"[dash] 登录失败 ip={ip}\n")
            time.sleep(LOGIN_DELAY_SEC)     # 固定延迟，压缩爆破速率
            raise ApiError("密码错误", 401)

        self.ctx.auth.clear_fails(ip)
        token, csrf = self.ctx.auth.new_session()
        sys.stderr.write(f"[dash] 登录成功 ip={ip}\n")
        self._json({"ok": True, "data": {"csrf": csrf, "ttl": self.ctx.auth.ttl}},
                   extra={"Set-Cookie": self._cookie(token, self.ctx.auth.ttl)})

    def _cookie(self, token: str, max_age: int) -> str:
        """拼 Set-Cookie。SameSite=Strict 让浏览器根本不把 Cookie 发给跨站请求。"""
        parts = [
            f"{COOKIE_NAME}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={max_age}",
        ]
        if self.ctx.auth.secure_cookie:
            # 只有走 HTTPS 时才加 Secure，否则本地 http://127.0.0.1 会收不到 Cookie
            parts.append("Secure")
        return "; ".join(parts)


class Server(ThreadingHTTPServer):
    """多线程 HTTP 服务。

    ThreadingHTTPServer 每个请求一个线程：控制台同时只有一两个页面在轮询，
    但要保证「一个慢请求（比如 start 里等 1.2 秒）不会把别的请求堵住」。
    daemon_threads=True：主线程退出时不等这些请求线程，避免 Ctrl+C 卡住。
    """
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------------------
# 应用装配
# ---------------------------------------------------------------------------


class App:
    """把认证、进程、行情、快照拼在一起，handler 只跟它打交道。

    请求生命周期（一个 /api/state 为例）：
        Handler.do_GET
          -> 查 Cookie 拿 session（失败 401）
          -> App.snapshot()
               -> BotController.status()      进程活着吗、pid 多少
               -> PriceFeed.snapshot()        最新价（控制台自己拉）
               -> read_json(state_file)       持仓与已实现盈亏（策略写的）
               -> tail_jsonl(journal)         最近成交（策略追加的）
               -> BotController.levels_for()  档位（带缓存，避免反复校验参数）
          -> 序列化成 JSON 返回

    为什么 snapshot 不做缓存：
        数据文件很小，读一次是微秒级；而缓存会引入「页面显示的和实际不一致」
        的窗口期，在交易场景里这个代价远大于省下的那点 IO。
    """

    def __init__(self, root: str, web_dir: str, state_dir: str, log_dir: str,
                 auth: Auth, mysql_dsn: str = ""):
        self.root = root
        self.web_dir = web_dir
        self.auth = auth
        self.bot = BotController(root, state_dir, log_dir, mysql_dsn)
        self.feed = PriceFeed(self.bot.profile["symbol"],
                              mode_of(self.bot.profile)["sandbox"],
                              self.bot.profile["exchange"],
                              self.bot.profile["proxy"])
        self.feed.start()
        self.tickers = TickerBoard(self.bot.profile["exchange"],
                                   mode_of(self.bot.profile)["sandbox"],
                                   self.bot.profile["proxy"])
        self.tickers.start()

    def multi(self) -> Dict[str, Any]:
        """多币种面板：管理器状态 + 数据库里的实例汇总 + 最近成交。

        为什么实例数据以数据库为准而不是状态文件：
            状态文件只在管理器自己的视角里（pid、重启次数），
            而盈亏、成交、净值是子进程写进 MySQL 的。两边拼起来，
            才会出现「页面显示运行中、但盈亏是三小时前」这种对不上的情况。
            所以这里优先用 DB 行，状态文件只补充 pid / 重启次数。
        """
        st = self.bot.multi_status()
        reader = MySQLReader(self.bot.mysql_dsn)
        rows = reader.summary(limit=60) if reader.enabled else []
        agg = reader.aggregate() if reader.enabled else {}
        trades = reader.recent_trades(limit=60) if reader.enabled else []

        # 按实例的档位明细：前端「网格档位」下拉选中的是哪一路，就只画哪一路。
        # 档位价格用实例启动时的 base_price / grid_pct 复刻（与 build_levels 同源），
        # 持仓事实来自 sg_position；没有实例的实例键直接不生成，页面显示「无」。
        ladders: Dict[str, Dict[str, Any]] = {}
        if reader.enabled:
            for r in rows:
                try:
                    iid = int(r["id"])
                    held = {int(p["level_idx"]): p for p in reader.positions(iid)}
                    base = float(r.get("base_price") or 0)
                    pct = float(r.get("grid_pct") or 0)
                    mx = int(r.get("max_levels") or 0)
                    levels: List[float] = []
                    if base > 0 and pct > 0:
                        n = max(1, min(mx, 60))
                        cfg = GridConfig(symbol=r["symbol"], direction=r["direction"],
                                         base_price=base, grid_pct=pct,
                                         grid_count_down=n, grid_count_up=n,
                                         order_notional=float(r.get("order_notional") or 0),
                                         max_open_levels=mx, monitor_enabled=False,
                                         monitor_thread=False, log_dir="")
                        levels = build_levels(cfg)
                    ladders[str(iid)] = {
                        "price": float(r.get("price") or 0),
                        "rows": [
                            {"i": i, "price": round(p, 6), "held": i in held,
                             "entry": round(float(held[i]["entry_price"]), 6) if i in held else None}
                            for i, p in enumerate(levels)
                        ],
                    }
                except Exception:
                    continue        # 单个实例参数异常不该让整个面板 500
        return {
            "manager": {k: v for k, v in st.items() if k != "instances"},
            "db": {
                "enabled": bool(reader.enabled),
                "dsn": mask_dsn(self.bot.mysql_dsn) if self.bot.mysql_dsn else "",
                "error": reader.error,
            },
            "instances": jsonable(rows),
            "aggregate": jsonable(agg),
            "trades": jsonable(trades),
            "ladders": jsonable(ladders),
            "expected": len([c for c in self.bot.profile["multi_symbols"].split(",") if c])
                        * len([m for m in self.bot.profile["multi_markets"].split(",") if m]),
        }

    def snapshot(self) -> Dict[str, Any]:
        """页面要的全部数据，一次返回。

        为什么不做分页/多接口：
            数据量很小（101 档 + 60 笔成交 + 40 行日志），一次拉完最简单，
            前端也只需要一个定时器，不会出现「价格更新了、成交还没更新」的错位。
        """
        prof = self.bot.profile
        mode = mode_of(prof)
        price_info = self.feed.snapshot()
        # 行情线程跟页面参数可能短暂不一致（刚改了参数还没重建连接）
        self.feed.set_target(prof["symbol"], mode["sandbox"],
                             prof["exchange"], prof["proxy"])

        state_path = self.bot.state_file(prof["direction"], mode["sandbox"], prof["symbol"])
        state = read_json(state_path)
        positions: Dict[str, Any] = state.get("positions") or {}
        realized = float(state.get("realized_pnl") or 0.0)
        fees = float(state.get("fees") or 0.0)
        price = float(price_info["last"] or 0.0)
        # base 的三级兜底：用户填的基准价 > 实时价 > 0（页面显示「—」）。
        # 机器人启动时如果 --base-price 0，仓位是按「启动那一刻的价」铺的；
        # 控制台这边用实时价只是为了让空闲时也能看到档位预览，两者会略有差异，
        # 所以页面在「未运行」时会明确标注这是预览。
        base = float(prof["base_price"] or 0.0) or price
        is_long = prof["direction"] == "long"

        levels = self.bot.levels_for(prof, base) if base > 0 else []
        summary = summarize(positions, realized, fees, price or base, is_long) if base else {}

        held = {int(k) for k in positions.keys()}
        grid_rows = [
            {
                "i": i,
                "price": round(p, 6),
                "held": i in held,
                "entry": round(float(positions[str(i)]["entry"]), 6) if i in held else None,
            }
            for i, p in enumerate(levels)
        ]

        trades = tail_jsonl(state_path + ".trades.jsonl", TRADE_LIMIT)
        log_path = self.bot.status().get("child_log") or ""
        logs = tail_lines(log_path, LOG_TAIL_LINES) if log_path else []

        run = self.bot.status()
        open_count = int(state.get("open_count") or 0)
        close_count = int(state.get("close_count") or 0)
        return {
            "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "profile": prof,
            # 回测模式下没有对应的交易环境，徽标要说清楚，
            # 否则页面显示「测试网·模拟盘」但实际什么都没跑，容易误判
            "mode_label": (mode["label"] if prof["mode"] in MODES
                           else "历史回测（交易进程未启动）"),
            "run": {
                "running": run["running"],
                "pid": run["pid"],
                "adopted": run.get("adopted", False),
                "uptime": int(time.time() - run["started_at"]) if run.get("started_at") else 0,
                "state_file": os.path.basename(state_path),
            },
            "price": {
                "last": round(price, 6),
                "ts": price_info["ts"],
                "stale": price_info["stale"],
                "error": price_info["error"],
                "vs_base_pct": round((price - base) / base * 100, 3) if base else 0.0,
            },
            "grid": {
                "base_price": round(base, 6),
                "grid_pct": prof["grid_pct"],
                "count": len(levels),
                "low": round(levels[0], 6) if levels else 0,
                "high": round(levels[-1], 6) if levels else 0,
                "rows": grid_rows,
                "preview": not run["running"],
            },
            "account": {
                "open_levels": len(positions),
                "max_levels": prof["max_levels"],
                "cost": round(float(summary.get("cost", 0.0)), 4),
                "unrealized": round(float(summary.get("unrealized", 0.0)), 4),
                "realized": round(realized, 4),
                "total": round(float(summary.get("total", realized)), 4),
                "fees": round(fees, 4),
                "trades": int(state.get("trades") or 0),
                "open_count": open_count,
                "close_count": close_count,
                "peak_levels": int(state.get("peak_levels") or 0),
                "stopped": bool(state.get("stopped")),
                "stop_reason": str(state.get("stop_reason") or ""),
                "close_ratio": round(close_count / open_count, 4) if open_count else 0.0,
                "notional": prof["notional"],
                "exposure": round(len(positions) * float(prof["notional"]), 2),
                "max_exposure": round(float(prof["max_levels"]) * float(prof["notional"]), 2),
                "pnl_on_capital": round(
                    pnl_ratio(float(summary.get("total", 0.0)),
                              float(prof["max_levels"]) * float(prof["notional"])) * 100, 2),
                # 整体浮盈率：分段止盈的触发口径就是它，页面直接显示，
                # 用户能看见「离下一级还差多少」，不用自己拿计算器算。
                "unrealized_ratio": round(
                    float(summary.get("unrealized", 0.0))
                    / float(summary.get("cost") or 1.0) * 100, 3)
                if summary.get("cost") else 0.0,
            },
            # 分段止盈：配置 + 已触发的级别。前端据此显示「L1 已触发」。
            "tp": {
                "ladder": prof["tp_ladder"],
                "done": state.get("tp_done") or [],
            },
            "positions": sorted(
                [
                    {
                        "level": int(k),
                        "entry": round(float(v.get("entry") or 0), 6),
                        "qty": round(float(v.get("qty") or 0), 6),
                        "notional": round(float(v.get("notional") or 0), 2),
                        "fee": round(float(v.get("fee") or 0), 6),
                        "unrealized": round(
                            ((price - float(v.get("entry") or 0)) if is_long
                             else (float(v.get("entry") or 0) - price)) * float(v.get("qty") or 0), 4
                        ) if price else 0.0,
                    }
                    for k, v in positions.items()
                ],
                key=lambda x: x["level"], reverse=True,
            ),
            "trades": trades,
            "logs": logs,
        }


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="SOL 网格网页控制台（默认只监听本机）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--host", default="127.0.0.1",
                   help="监听地址；改成 0.0.0.0 会暴露到公网（务必配合 HTTPS/隧道）")
    p.add_argument("--port", type=int, default=8787, help="监听端口")
    p.add_argument("--password-file", default=None,
                   help="从文件读密码（第一行）；不传则读环境变量 DASH_PASSWORD")
    p.add_argument("--state-dir", default="state", help="状态/账本目录")
    p.add_argument("--log-dir", default="logs", help="日志目录")
    p.add_argument("--web-dir", default=None, help="静态页目录，默认脚本旁的 webui/")
    p.add_argument("--mysql-dsn", default="",
                   help="MySQL DSN（mysql://user:pass@host:3306/solgrid）；"
                        "默认读环境变量 SOLGRID_MYSQL_DSN，空则不落库")
    p.add_argument("--session-ttl", type=int, default=SESSION_TTL_DEFAULT,
                   help="会话有效期（秒）")
    p.add_argument("--secure-cookie", action="store_true",
                   help="Cookie 加 Secure 标记（只在 HTTPS 后面开，否则本地登录不了）")
    return p.parse_args(argv)


def load_password(args: argparse.Namespace) -> str:
    """密码来源：--password-file > DASH_PASSWORD。

    没有默认值，也没有「空密码就跳过认证」的开关——
    交易台暴露出去等于把账户交给扫描器，宁可启动失败。
    """
    if args.password_file:
        try:
            with open(args.password_file, "r", encoding="utf-8") as fh:
                pw = fh.readline().strip()
        except OSError as exc:
            raise SystemExit(f"读取密码文件失败: {exc}")
    else:
        pw = (os.environ.get("DASH_PASSWORD") or "").strip()

    if not pw:
        raise SystemExit(
            "未设置登录密码，拒绝启动。\n"
            "  export DASH_PASSWORD='一个足够长的密码'\n"
            "  或 --password-file /etc/solgrid/dash.pass（建议 chmod 600）\n"
            "密码要求：至少 10 位，不要用 sol / 123456 这类字典词。"
        )
    if len(pw) < 10:
        raise SystemExit("密码太短（至少 10 位）。这个页面能启停真实交易，不要凑合。")
    return pw


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    root = os.path.dirname(os.path.abspath(__file__))
    web_dir = args.web_dir or os.path.join(root, "webui")
    if not os.path.isfile(os.path.join(web_dir, "index.html")):
        raise SystemExit(f"找不到前端页面：{web_dir}/index.html")

    # 启动顺序：前端文件 -> 密码 -> 认证 -> 应用 -> 监听。
    # 任何一步失败都在「绑定端口之前」报错，不会留下一个半启动的服务占着端口。
    password = load_password(args)
    auth = Auth(password, args.session_ttl, args.secure_cookie)
    # App 构造时会顺带启动行情线程；它只读公共接口，不需要 API 密钥，
    # 所以「机器人没跑」的时候页面照样有价格。
    app = App(root, web_dir, args.state_dir, args.log_dir, auth, args.mysql_dsn)

    # allow_reuse_address=True 在单元里设过了：重启时不用等 TIME_WAIT 过去
    httpd = Server((args.host, args.port), Handler)
    httpd.app = app  # type: ignore[attr-defined]

    shown_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    print("=" * 64)
    print(f"  网格控制台已启动：http://{shown_host}:{args.port}")
    print(f"  状态目录：{os.path.abspath(args.state_dir)}")
    print(f"  日志目录：{os.path.abspath(args.log_dir)}")
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("  [警告] 正在监听非本机地址。裸 HTTP 会明文传输密码，")
        print("         请务必用 SSH 隧道（ssh -L 端口:127.0.0.1:端口）或 nginx + HTTPS。")
    print("  Ctrl+C 停止控制台（会一并优雅停止机器人）")
    print("=" * 64)

    def _shutdown(signum, _frame):
        # shutdown() 必须在另一个线程里调：serve_forever 正在主线程跑，
        # 在信号处理器里直接调会死锁（标准库文档明确写了这一点）。
        print(f"\n收到信号 {signum}，正在停止…")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except (ValueError, OSError):  # pragma: no cover
                pass

    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        # 控制台退出时一并停掉机器人：
        # 否则会出现「人以为关了、策略还在悄悄下单」的最坏情况。
        try:
            app.bot.stop()
        except Exception as exc:  # pragma: no cover
            print(f"停止机器人时出错（可手动检查进程）: {exc}")
        app.feed.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
