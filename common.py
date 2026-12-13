# -*- coding: utf-8 -*-
"""
common.py — SOL 网格策略公共模块
================================================================================

本模块只放两个策略脚本都要用的东西，避免在 grid_single.py / grid_dual.py 里
重复抄同样的代码：

    1. GridConfig      —— 所有可调参数集中在一个 dataclass 里，改参数只改一处
    2. build_levels()  —— 根据基准价、格宽、格数生成「等比」网格档位
    3. ExchangeClient  —— ccxt 连接封装，屏蔽「模拟盘」和「真实盘」的差异
    4. StateStore      —— 状态落盘，程序崩溃/重启后能恢复每档持仓
    5. setup_logger    —— 统一日志格式

--------------------------------------------------------------------------------
设计取舍说明（重要，决定策略能不能上实盘）
--------------------------------------------------------------------------------

【取舍一】为什么用「轮询触发式」而不是「挂单式」

  挂单式（交易所里常说的"网格机器人"）：
      启动时就把每一档的限价单挂在订单簿上，某档成交后立刻反手在对面挂单。
      优点：吃 maker 手续费（比 taker 便宜 5~10 倍），无轮询延迟。
      缺点：订单生命周期管理极其复杂——断线重连要核对挂单、部分成交要拆单、
            交易所对单个交易对的挂单数量有上限、改参数要先全撤。

  轮询触发式（本实现）：
      每隔 poll_interval 秒拉一次最新价，判断价格是否「穿过」了某个档位，
      穿过了就按市价下一单。
      优点：实现简单、状态清晰、崩溃重启只要读回 json 就能续跑。
      缺点：吃 taker 手续费，且有轮询延迟，急跌时成交价会明显偏离档位价。

  结论：本仓库用于学习原理、验证盈亏结构、做参数敏感性测试。资金量做大之前，
        请把下单层换成挂单式，否则手续费会吃掉一大半利润。

【取舍二】为什么网格是「等比」而不是「等差」

  等差网格：档位间隔固定，比如每 2 USDT 一档。
      价格 150 时一档是 1.33%，价格 300 时一档只有 0.67%——同样的资金，
      高价区一格的收益率直接减半，越往上越不划算。

  等比网格：档位间隔按百分比，每一档都是 1% 或 1.2%。
      不管 SOL 在 80 还是 400，每一格的「低买高卖利润率」恒定。
      SOL 这种波动率高、价格区间跨度大的标的，等比是标准做法。

【取舍三】手续费

  网格策略赚的是「一格价差 × 成交次数」，利润本来就薄。
  假设格宽 1%，来回两次市价单（买+卖）共 0.1% 手续费，看起来只占 10%，
  但如果格宽设成 0.3%，手续费直接吃掉 33% 的毛利，再算上滑点就是负期望。
  所以：格宽 / 手续费 的比值至少要 > 5，最好 > 10。

风险提示：本代码仅用于学习与研究，不构成任何投资建议。
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import random
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

# =============================================================================
# 1. 日志
# =============================================================================

# 全仓统一的时间格式。日志解析脚本（grep/awk）依赖这个格式，不要随手改
LOG_TIME_FMT = "%Y-%m-%d %H:%M:%S"
LOG_LINE_FMT = "%(asctime)s | %(levelname)-5s | %(run_id)s | %(message)s"


def setup_logger(
    name: str,
    level: Optional[int] = None,
    log_file: Optional[str] = None,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
    console: bool = True,
    run_id: str = "main",
) -> logging.Logger:
    """创建统一格式的 logger，同时支持「控制台」和「滚动文件」两个出口。

    为什么长驻进程必须写文件日志
        策略部署到 Ubuntu 服务器后是通过 systemd 拉起来的，你不会一直挂着 SSH。
        只往 stdout 打日志的话，进程一重启（或 systemd 轮转 journal），
        前因后果全丢——而复盘「为什么那一格没买」恰恰只能靠历史日志。

    为什么用 RotatingFileHandler 而不是自己按天切
        systemd 托管的进程没有 cron 帮你切文件，日积月累一个日志能涨到几个 G，
        把磁盘写满之后进程会因为「写日志失败」直接崩掉。
        RotatingFileHandler 是进程内的，按大小自动滚动并删除最旧的备份，
        不需要任何外部依赖，适合单机部署。

    参数：
        name           logger 名称。多个策略实例请用不同名字，
                       否则第二个实例会直接复用第一个的 handler，日志写进同一个文件。
        level          日志级别（int）。None 表示用 INFO。
        log_file       文件路径。None 表示只输出到控制台。
        max_bytes      单个日志文件的大小上限，默认 10MB
        backup_count   保留多少个历史文件，默认 5 个（即最多占 60MB）
        console        是否同时输出到 stdout（systemd 下建议 True，方便 journalctl）
        run_id         本次运行的标识，会出现在每行日志里。
                       同一台机器跑多份配置时，靠它能分清哪行是哪个进程打的。

    返回：
        已配置好的 Logger。重复调用同一个 name 会直接返回已有实例，
        不会重复添加 handler（否则日志会打印两遍、三遍）。
    """
    logger = logging.getLogger(name)

    # 防止同一个 name 重复 add handler，否则日志会打印多份
    if logger.handlers:
        return logger

    logger.setLevel(level if level is not None else logging.INFO)

    formatter = logging.Formatter(fmt=LOG_LINE_FMT, datefmt=LOG_TIME_FMT)

    # ---- 出口 1：控制台 ----
    # 用 stdout 而不是 stderr：systemd 的 StandardOutput 抓的是 stdout，
    # 保持一致才不会出现「一半日志进 journal、一半进文件」的诡异情况。
    if console:
        stream = logging.StreamHandler(stream=sys.stdout)
        stream.setFormatter(formatter)
        logger.addHandler(stream)

    # ---- 出口 2：滚动文件 ----
    if log_file:
        # 目录可能不存在（第一次部署、或者被清理掉了），必须先建
        parent = os.path.dirname(os.path.abspath(log_file))
        os.makedirs(parent, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=max(1024, int(max_bytes)),
            backupCount=max(1, int(backup_count)),
            encoding="utf-8",   # 必须显式指定。Ubuntu 上 LANG=C 时默认是 ascii，
                                # 中文日志会直接抛 UnicodeEncodeError 把进程打死
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    # 不往 root logger 冒泡，避免和 ccxt / urllib3 的日志混在一起
    logger.propagate = False

    # run_id 通过 LogRecord 工厂注入，这样每条日志都自动带上，不用每次手写
    _attach_run_id(logger, run_id)

    return logger


def _attach_run_id(logger: logging.Logger, run_id: str) -> None:
    """给 logger 的所有 handler 打上同一个 run_id。

    实现方式：包装 record 工厂，往每条记录里塞 run_id 字段。
    这比在每次 log.info() 里手写更可靠，也不会有遗漏。
    """
    old_factory = logger.makeRecord

    def _factory(*args, **kwargs):
        record = old_factory(*args, **kwargs)
        if not hasattr(record, "run_id"):
            record.run_id = run_id
        return record

    logger.makeRecord = _factory  # type: ignore[method-assign]


def set_log_level(logger: logging.Logger, level: str) -> None:
    """按字符串设置级别，方便命令行传 -v/--log-level。

    字符串写错时不应该崩，静默回落到 INFO —— 回测脚本因为一个拼写错误
    直接退出，比日志少打几行更影响效率。
    """
    lvl = getattr(logging, str(level).upper(), logging.INFO)
    logger.setLevel(lvl)
    for handler in logger.handlers:
        handler.setLevel(lvl)


# =============================================================================
# 2. 参数配置
# =============================================================================


# -----------------------------------------------------------------------------
# 格宽 vs 手续费的相对门槛
#
# 单笔净收益 = (平仓幅度 - 2 × 单边费率) × 单格金额
# 平仓幅度要么是格宽（反弹一格平），要么是止盈阈值（逐档止盈），
# 所以这两个值都必须大于「往返费率」，否则每笔成交注定是负的，
# 跟行情涨跌无关，属于下单前就能算出来的确定性亏损。
#
# 把门槛写成常量而不是散落在各处的魔法数字：
# 交易所费率变了、或者有人想调整保守程度，只改这两个值。
# -----------------------------------------------------------------------------
FEE_FLOOR_RATIO = 2.0      # 硬门槛：等于往返费率，低于它每笔必赔
# 舒适区取 3 倍：这是实测出来的，不是拍脑袋。
# 合约 0.05% 费率下 0.15% 格宽（3×）单笔净 +0.01U，7 天里成交 1546 笔，
# 比 0.05% 格宽（0.5×，每笔净 -0.01U，1894 笔）总收益高一个量级；
# 而 6× 会把门槛抬到 0.30%，成交掉到 1028 笔，反而少赚。
FEE_COMFORT_RATIO = 3.0


def round_trip_fee(fee_rate: float) -> float:
    """往返费率（一开一平）。网格每笔成交都是这个成本。"""
    return float(fee_rate) * 2.0


def fee_floor_pct(fee_rate: float, ratio: float = FEE_FLOOR_RATIO) -> float:
    """格宽的理论下限。ratio=2 是打平线，ratio=6 是舒适线。"""
    return float(fee_rate) * ratio


def grid_fee_verdict(grid_pct: float, fee_rate: float,
                     notional: float = 20.0,
                     show_cli_hint: bool = True) -> Tuple[str, str]:
    """判定格宽相对手续费是否够厚。

    返回 (等级, 说明)，等级取值：
        "ok"    格宽 ≥ 6 倍费率，单笔利润有余量
        "thin"  能打平但太薄，滑点/跳空一吃就亏
        "fatal" 格宽 < 往返费率，每笔必赔

    为什么把「说明」一起返回：这三个等级要在三个地方用（构造配置、
    取到真实费率后复查、控制台接口），文案必须一致。各写一份的话，
    同一件事会出现三种说法，用户根本不知道该信哪个。
    """
    g = float(grid_pct)
    f = float(fee_rate)
    rt = round_trip_fee(f)
    per_trade = (g - rt) * float(notional)
    suggest = fee_floor_pct(f, FEE_COMFORT_RATIO)

    if g + 1e-15 < rt:
        return "fatal", (
            f"格宽 {g * 100:.4f}% < 往返手续费 {rt * 100:.4f}%"
            f"（单边 {f * 100:.4f}% × 2），每格成交净亏 "
            f"{abs(per_trade):.4f}U，跑得越久亏得越多。\n"
            f"  请把格宽至少设到 {fee_floor_pct(f) * 100:.2f}%，"
            f"建议 {suggest * 100:.2f}%（约 {int(FEE_COMFORT_RATIO)}× 费率）。"
            # 命令行专用的逃生阀提示：网页上根本没有这个开关，
            # 显示出来只会让人去找一个不存在的按钮。
            + ("\n  如确认要跑薄格宽做对照，加 --allow-thin-grid。"
               if show_cli_hint else "")
        )
    if g < fee_floor_pct(f, FEE_COMFORT_RATIO):
        return "thin", (
            f"格宽 {g * 100:.4f}% 相对手续费 {f * 100:.4f}% 偏薄"
            f"（{g / f:.1f}× 费率，单笔净 {per_trade:+.4f}U），"
            f"建议 ≥ {suggest * 100:.2f}% 以留出滑点余量"
        )
    return "ok", (
        f"格宽 {g * 100:.4f}% / 往返手续费 {rt * 100:.4f}%，"
        f"单笔净 {per_trade:+.4f}U（{g / f:.1f}× 费率）"
    )


# -----------------------------------------------------------------------------
# 行情元数据（markets）磁盘缓存 —— 启动慢的真正原因就在这里
# -----------------------------------------------------------------------------
# ccxt 每个新客户端在第一次请求前都要 load_markets：把全部 6000+ 交易对的
# 精度、最小下单量、taker/maker 费率一次性拉下来。实测 gate 主网 13.4 秒、
# 测试网 4.8 秒。而启动流程要找费率、又要找最新价，两个客户端各拉一遍，
# 用户看到的就是「点了启动，二十多秒页面没反应」。
#
# 这张表几小时才变一次（偶尔上新币、调精度），落盘缓存 12 小时是安全的。
# 缓存过期、或者手动加 --refresh-markets，就会重新拉一次。
# 缓存坏了不影响交易：读失败就当没有，直接走正常网络路径。
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache")
MARKETS_CACHE_TTL = 12 * 3600   # 秒
MARKETS_CACHE_VERSION = 2       # 写入结构变化时 +1，旧缓存自动失效

# 缓存里每个交易对只留这些字段。
# 交易所原始返回（market["info"]）占体积的 3/4（14MB -> 3.5MB），而且
# 它只在 parseMarket 阶段用一次，解析完就没用了。下单/算精度真正要的是
# id / type / precision / limits / contractSize 这几项，实测
# amount_to_precision、price_to_precision、limits.amount.min 都一致。
MARKETS_CACHE_KEYS = (
    "id", "symbol", "base", "quote", "settle", "baseId", "quoteId", "settleId",
    "type", "spot", "swap", "future", "option", "linear", "inverse",
    "contract", "contractSize", "active", "precision", "limits",
    "taker", "maker", "percentage", "tierBased", "feeSide",
)


def markets_cache_file(exchange_id: str, sandbox: bool, market_type: str) -> str:
    """缓存文件路径。主网/测试网、现货/合约分开存，混用会拿错精度。"""
    net = "testnet" if sandbox else "mainnet"
    return os.path.join(CACHE_DIR, f"markets_{exchange_id}_{net}_{market_type}.json")


def load_markets_cached(ex, *, exchange_id: str, sandbox: bool, market_type: str,
                        ttl: int = MARKETS_CACHE_TTL, refresh: bool = False,
                        log: Optional[logging.Logger] = None) -> Tuple[bool, float]:
    """先查磁盘缓存，命中就 set_markets，否则正常 load_markets 并回写。

    返回 (是否命中缓存, 缓存年龄/秒)。命中时年龄是缓存年龄，未命中是 0。
    """
    logger = log or logging.getLogger("markets")
    path = markets_cache_file(exchange_id, sandbox, market_type)

    if not refresh:
        try:
            age = time.time() - os.path.getmtime(path)
        except OSError:
            age = None
        if age is not None and 0 <= age <= ttl:
            try:
                with open(path, encoding="utf-8") as fh:
                    blob = json.load(fh)
                if blob.get("version") == MARKETS_CACHE_VERSION and blob.get("markets"):
                    ex.set_markets(blob["markets"])
                    if ex.markets and ex.markets_by_id:
                        logger.info("行情元数据用本地缓存（%.1f 小时前拉取，%d 个交易对）",
                                    age / 3600.0, len(ex.markets))
                        return True, age
                    logger.warning("行情缓存内容为空，改为重新拉取")
            except Exception as exc:
                # 缓存只是加速手段，坏了大不了重新拉，绝不能因为读缓存把启动搞挂
                logger.warning("行情缓存不可用（%s），改为重新拉取", exc)

    t0 = time.time()
    ex.load_markets()
    took = time.time() - t0
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = path + ".tmp"
        slim = {
            sym: {k: v for k, v in market.items() if k in MARKETS_CACHE_KEYS}
            for sym, market in ex.markets.items()
        }
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({
                "version": MARKETS_CACHE_VERSION,
                "exchange": exchange_id,
                "sandbox": bool(sandbox),
                "market_type": market_type,
                "saved_at": time.time(),
                "ccxt": _ccxt_version(),
                "markets": slim,
            }, fh, separators=(",", ":"))
        os.replace(tmp, path)
        logger.info("行情元数据已拉取并缓存（%d 个交易对，耗时 %.1fs）", len(ex.markets), took)
    except Exception as exc:
        logger.warning("行情元数据缓存写入失败（不影响交易）: %s", exc)
    return False, 0.0


def _ccxt_version() -> str:
    try:
        import ccxt
        return getattr(ccxt, "__version__", "")
    except Exception:  # pragma: no cover
        return ""


def market_type_of(symbol: str) -> str:
    """按符号推断账户类型：带冒号的是合约（"SOL/USDT:USDT"），否则现货。"""
    return "swap" if ":" in (symbol or "") else "spot"


def resolve_taker_fees(exchange_id: str, symbols: List[str], *, proxy: str = "",
                       timeout_ms: int = 8000, sandbox: bool = False,
                       refresh: bool = False) -> Tuple[Dict[str, Optional[float]], str]:
    """一次 load_markets 取多个 symbol 的 taker 费率。

    为什么要有这个「复数版」：控制台打开时要同时知道现货和合约的费率，
    用单数版就得 load_markets 两次，在连不上交易所的网络里就是
    两个 8 秒超时叠加（实测 /api/fees 会卡 30 秒，页面一直转圈）。
    一次连接读多个市场，把最坏情况从 2× 超时压回 1×。

    返回 ({symbol: fee}, 说明)。取不到的 symbol 值是 None。
    """
    try:
        import ccxt
    except ImportError:  # pragma: no cover
        return {s: None for s in symbols}, "缺少 ccxt 依赖"

    opts: Dict[str, Any] = {
        "enableRateLimit": True,
        "timeout": timeout_ms,
        # defaultType 按第一个 symbol 推断即可：load_markets 会一次性
        # 拉全部市场，现货/合约都能在里面找到。
        "options": {"defaultType": "swap" if ":" in (symbols[0] if symbols else "") else "spot"},
    }
    if proxy:
        opts["proxies"] = {"http": proxy, "https": proxy}

    out: Dict[str, Optional[float]] = {s: None for s in symbols}
    try:
        ex = getattr(ccxt, exchange_id)(opts)
        # 与交易端保持同一网络：测试网的 client 就得读测试网的 markets。
        # 顺带让「取费率」和「取最新价」共用同一份磁盘缓存，只拉一次表。
        if sandbox:
            ex.set_sandbox_mode(True)
        load_markets_cached(ex, exchange_id=exchange_id, sandbox=sandbox,
                            market_type=market_type_of(symbols[0] if symbols else ""),
                            refresh=refresh)
        for sym in symbols:
            market = ex.market(sym)
            if not market:
                continue
            fee = market.get("taker")
            if fee is None:
                fee = market.get("maker")
            out[sym] = float(fee) if fee is not None else None
        missing = [s for s, v in out.items() if v is None]
        src = f"{exchange_id} 公开接口"
        if missing:
            src += f"（未返回 {', '.join(missing)}）"
        return out, src
    except Exception as exc:  # 网络、限频、交易所拒绝，统一兜住
        return out, f"{exchange_id}: {type(exc).__name__}: {str(exc)[:120]}"


def resolve_taker_fee(exchange_id: str, symbol: str, *, proxy: str = "",
                      timeout_ms: int = 15000, sandbox: bool = False,
                      refresh: bool = False) -> Tuple[Optional[float], str]:
    """连一次交易所公开接口，取该 symbol 的真实 taker 费率。

    返回 (费率, 说明)。失败时费率是 None，说明里写明原因——
    调用方要能把原因打给用户看，而不是只打一行「查询失败」。

    为什么不用配置里的默认值兜住异常：现货 0.20% / 合约 0.05%，
    猜错一次就是 4 倍的手续费误差，足以让「每笔盈利」变成「每笔亏损」。
    宁可显式告诉用户「没取到，用的是兜底值」。

    只读公开接口，不需要 API key，模拟盘和实盘都能用。
    """
    fees, src = resolve_taker_fees(exchange_id, [symbol], proxy=proxy,
                                   timeout_ms=timeout_ms, sandbox=sandbox,
                                   refresh=refresh)
    return fees.get(symbol), src


def apply_real_fee(cfg: "GridConfig", log: Optional[logging.Logger] = None) -> str:
    """按交易所真实费率覆盖 cfg.fee_rate，并复查格宽门槛。

    返回一句人话，供启动时打印（用户看到的第一行就是真实的成本假设）。
    格宽不达标时抛 ValueError —— 由调用方决定是退出还是降级，
    这里不负责退出，因为回测也要调用它。
    """
    fee, src = resolve_taker_fee(cfg.exchange, cfg.symbol, proxy=cfg.proxy,
                                 sandbox=cfg.sandbox,
                                 refresh=getattr(cfg, "refresh_markets", False))
    if fee is None or fee <= 0:
        cfg.apply_fee_rate(cfg.fee_rate, "fallback")
        return (f"取真实费率失败（{src}），沿用兜底值 {cfg.fee_rate * 100:.4f}%；"
                f"这个数字可能偏低，盈亏仅供粗略参考")
    try:
        cfg.apply_fee_rate(fee, "exchange")
    except ValueError as exc:
        # 把「这个费率是从哪来的」补进拒绝信息：用户手填 0.05% 跑现货时，
        # 只看到「0.4% > 0.15%」会以为自己填错了参数，其实是交易所费率
        # 和他记忆里的不一样。来源写清楚，才知道该信哪个数。
        raise ValueError(f"{exc}\n  （费率来源：{src}，标的 {cfg.symbol}）") from None
    return (f"手续费率按 {src} 取到 {fee * 100:.4f}%（往返 {fee * 200:.4f}%，"
            f"{cfg.symbol}）")

@dataclass
class GridConfig:
    """网格策略的全部可调参数。

    用法：
        cfg = GridConfig(base_price=150, grid_pct=0.01, dry_run=True)
        bot = SingleGridBot(cfg)

    之所以用 dataclass 而不是字典：字段有类型提示，IDE 能自动补全，
    并且写错字段名会直接报错，不会静默失效（字典的经典坑）。
    """

    # ------------------------- 交易标的与模式 -------------------------
    # ccxt 统一符号格式：
    #     现货永续   "SOL/USDT:USDT"   <- 双向网格必须用合约，现货不能做空
    #     现货       "SOL/USDT"
    symbol: str = "SOL/USDT:USDT"

    # True = 模拟盘：只拉真实行情，不真实下单，用内存账户记账
    # 上线前请务必先在 dry_run 下跑够时间，确认成交逻辑和账目对得上
    dry_run: bool = True

    # True = 完全不联网（连行情都不拉），只用于离线跑回测/单元测试
    offline: bool = False

    # API 凭证。强烈建议用环境变量注入，不要写死在代码里再提交到 git
    api_key: str = ""
    api_secret: str = ""
    password: str = ""  # OKX 需要 passphrase，币安/Bybit 不需要

    # 交易所（ccxt 的 id）：binance / okx / bybit / gate ...
    # 换所只改这一个字符串，不用动 ExchangeClient 里的代码
    exchange: str = "binance"

    # True = 走测试网（sandbox）。
    # 币安合约测试网是 testnet.binancefuture.com：密钥独立、余额是假钱、
    # 撮合真实，用来验证「下单 / 平仓 / 精度 / 杠杆」这条路是否真的通。
    # 注意：测试网的行情由沙盒独立撮合，价格大体跟随真实市场但深度很差、
    # 跳动更钝，所以基准价一律用 --base-price 0 自动取当前价，
    # 不要照抄示例里的 150（那是早期行情，当前 SOL 在 57 附近）。
    sandbox: bool = False

    # HTTP(S) 代理，形如 "http://127.0.0.1:7890"。空字符串 = 直连。
    # 国内直连币安主网（fapi.binance.com）基本必然超时，需要出口代理；
    # 测试网（testnet.binancefuture.com）实测可以直连，通常不用配。
    proxy: str = ""

    # True = 忽略本地 markets 缓存，强制重新向交易所拉一次交易对元数据。
    #
    # 平时保持 False：缓存在 cache/ 目录里，12 小时有效，启动时省掉
    # 一次 5~13 秒的 load_markets（详见 load_markets_cached 的注释）。
    # 什么情况下要开：交易所刚调了某币的最小下单量/精度，而缓存还是旧的，
    # 表现为「下单被拒: 数量精度不对」——这时加 --refresh-markets 重跑一次即可。
    refresh_markets: bool = False

    # 是否双向持仓模式（hedge mode）。
    # 币安/OKX 的合约账户默认可能是「单向持仓(one-way)」，
    # 单向模式下 sell 一张空仓单就是开空，比较省事，所以默认 False。
    # 如果你的账户已经是双向持仓，必须置 True，否则下单会报 position side 错误。
    hedge_mode: bool = False

    # ------------------------- 网格几何参数 -------------------------
    # 基准价：网格以这个价格为中心向上下展开。
    # 实盘建议传 0 让它自动取启动时的最新价（见 resolve_base_price）
    base_price: float = 150.0

    # 格宽（等比），0.0015 表示相邻两档相差 0.15%
    #
    # 为什么默认是 0.15% 而不是教程里常见的 0.4%~1.2%：
    # 门槛由手续费决定，不由「别人怎么配」决定。合约 taker 0.05% 时
    # 往返成本 0.10%，0.15% 格宽每格净赚 0.05%（20U 单格 = +0.01U），
    # 是「够覆盖成本 + 成交次数不塌」的折中点；实测 0.15% 比 0.05%
    # 成交只少 18%，单笔利润却从 -0.01U 变成 +0.01U。
    # 现货费率是 0.1%~0.2%，这个默认值会被门槛拒绝启动，必须调大到 0.5%。
    grid_pct: float = 0.0015

    # 基准价上方 / 下方各铺多少档
    grid_count_up: int = 15
    grid_count_down: int = 15

    # ------------------------- 仓位参数 -------------------------
    # 每一格投入的「名义金额」(USDT)。比如 50 表示每档买 50U 的 SOL
    order_notional: float = 50.0

    # 杠杆倍数（仅合约有意义）。
    # 杠杆不改变盈亏比例，只改变保证金占用和爆仓距离：
    # 3 倍杠杆下，价格反向约 30% 才会爆仓（还要扣维持保证金）。
    # 网格是逆势加仓策略，杠杆一定不要超过 5 倍。
    leverage: int = 3

    # ------------------------- 风控参数 -------------------------
    # 最多同时持有多少档。这是网格最重要的安全阀：
    # 没有它，单边下跌时会把所有档位买满，然后价格继续跌 → 爆仓
    max_open_levels: int = 20

    # 价格硬止损：跌破「最低档再往下 stop_loss_pct」时全部平仓并停机
    stop_loss_pct: float = 0.15

    # 整体止盈：累计净收益率达到该值就全部平仓并停机。0 表示不启用（长跑模式）
    take_profit_ratio: float = 0.0

    # 分段止盈阶梯：((触发浮盈率, 减仓比例), ...)，按触发率升序。
    # 例：((0.05, 0.3), (0.10, 0.3), (0.15, 1.0))
    #     = 持仓整体浮盈 5% 平掉 30%、10% 再平 30%、15% 清空。
    # 触发口径是「整体浮盈率」= 全部持仓浮盈 / 全部持仓成本，
    # 不是逐档各自止盈（那是网格本身的「涨一格卖一格」，两套逻辑不要混）。
    # 空元组 = 不启用。命令行写法见 parse_tp_ladder()。
    tp_ladder: Tuple[Tuple[float, float], ...] = ()

    # 触发口径。三种口径的差别只在「什么时候算该落袋」，平仓本身完全一样：
    #   avg   —— 按整体浮盈率（浮盈/持仓成本）分档减仓，用 tp_ladder。
    #            看的是「这批货整体赚了多少」，不管钱是压在哪一档上。
    #   level —— 按每一档自己的收益率，各自到线各自平（用 tp_level_pct）。
    #            会接管「涨一格卖一格」：档位只按自己的目标价走，不走相邻格。
    #   step  —— 按价格从本轮最低开仓价起涨的幅度，每涨 tp_step_pct 减 tp_step_levels 档。
    #            不看浮盈率，只看价格位置，适合「下跌接货、反弹分批出」的直觉操作。
    # 默认口径选 level：它是唯一「每笔成交都能单独算清盈亏」的口径。
    # avg 口径依赖「整批浮盈率」，而整批浮盈率被逐格平仓一路抽干
    # （19 段回测里中位数峰值只有 1.14%），5% 的触发线根本摸不到。
    tp_mode: str = "level"
    # 单档收益率触发线 0.3%：0.15% 格宽下约等于「两格」，扣掉 0.10%
    # 往返手续费后每档净赚 0.2%。设成 1.5%（旧默认）会一直不触发，
    # 沦为「只买不卖」；设成 0.1% 则正好被手续费吃掉。
    tp_level_pct: float = 0.003
    tp_step_pct: float = 0.02     # step 口径：每隔多少涨幅减一批
    tp_step_levels: int = 2       # step 口径：每批减几档

    # 价格跑出网格区间后，是否禁止开新仓（只允许平仓）。
    # 建议保持 True：网格跑出区间说明趋势已经走坏，继续逆势加仓没有意义
    block_open_out_of_range: bool = True

    # ------------------------- 持仓健康度闸门 -------------------------
    # 这一组参数对应 monitor.py 的 BuybackGate：
    # 「买入的格子已经很多，但卖出的格子跟不上，就先别买了」
    # 它是 max_open_levels 的「柔性版本」：max_open_levels 是一刀切的硬上限，
    # 而闸门看的是「买入与卖出是否平衡」，能更早发现「在下跌里不停接货」。
    monitor_enabled: bool = True

    # 累计买入到多少格才开始监管。这个前置门槛不能省：
    # 冷启动时 buy=8/sell=0 是完全正常的建仓过程，不该被拦。
    monitor_buy_trigger: int = 10

    # 去化率下限：sell_count / buy_count 低于它就暂停买入
    monitor_min_sell_ratio: float = 0.66

    # 去化率恢复到多少才解除暂停。必须严格大于上面的下限，否则闸门会反复开合
    monitor_resume_ratio: float = 0.75

    # 是否启动独立的只读监控打印线程（不参与交易决策，只观察）
    monitor_thread: bool = True

    # 监控线程的打印间隔（秒）
    monitor_interval: float = 10.0

    # ------------------------- 运行参数 -------------------------
    # 轮询间隔（秒）。太小会触发交易所限频（币安合约 2400 权重/分钟）
    poll_interval: float = 3.0

    # taker 手续费率，0.0005 = 0.05%。请按自己 VIP 等级改。
    # fee_rate_auto=True 时这个值只是「取不到真实费率」时的兜底。
    fee_rate: float = 0.0005

    # 启动时用交易所返回的真实 taker 费率覆盖上面的 fee_rate。
    #
    # 为什么需要它：现货 taker（gate 0.20%、binance 0.10%）和合约
    # （0.02%~0.05%）差 2~10 倍，用一个全局值必然有一边是错的。
    # 本项目真实踩过：现货按 0.05% 计费，实付 0.20%，
    # 12 分钟 5 路现货漏记 0.69U 手续费，报告里的现货亏损被低估 4 倍。
    #
    # 默认 False（=按给定费率当场判定），由入口显式打开：
    # 反向默认的话，任何「直接 new 一个 GridConfig」的脚本都会跳过
    # 格宽门槛检查却不自知——那正是这个改动要消灭的静默失败。
    fee_rate_auto: bool = False

    # 费率来源标记，写进日志和看板：「exchange」(交易所) /「manual」(手填)
    # /「fallback」(取不到，用兜底值)。看到 fallback 就该怀疑盈亏不真。
    fee_rate_source: str = "manual"

    # 允许「格宽 < 往返费率」时继续启动。
    #
    # 实盘/模拟盘必须 False：那种配置每格成交都是净亏，跑越久亏越多，
    # 没有理由让它悄悄启动（本项目真实跑过 0.05% 格宽 + 0.05% 费率，
    # 每格净 -0.01U，43 笔成交只有 4 笔止盈是赚的）。
    # 回测/研究脚本要扫薄格宽做对照实验，必须显式置 True——
    # 让「放开限制」成为一次有意识的操作，而不是默认行为。
    allow_thin_grid: bool = False

    # 状态文件路径。None 表示不落盘（纯内存，重启即失忆）
    state_file: Optional[str] = None

    # 「停止标记」文件。外部（管理器/网页控制台）往这个路径写一个文件，
    # 主循环看到就在本轮结束后优雅退出。None = 自动推导成 {state_file}.stop。
    #
    # 为什么在信号之外还要一条文件通道：
    #     Windows 上给别的进程发信号依赖「共享控制台」——由 SSH、计划任务、
    #     无控制台的父进程拉起来的子进程常常收不到 SIGBREAK，只能硬杀，
    #     最后一条状态和汇总就丢了。落一个文件最笨，但跨控制台、跨会话、
    #     跨容器都成立。
    stop_file: Optional[str] = None

    # ------------------------- 多实例与落库 -------------------------
    # 实例标识。同一 symbol / 市场 / 方向 / 环境 组合必须唯一，
    # 它是 MySQL 里 sg_instance 的业务主键，也是日志文件名的来源。
    # 留空时由 default_instance_key 自动推导（symbol|direction|env|dry）。
    instance_key: str = ""

    # MySQL DSN，形如 mysql://user:pass@host:3306/solgrid。
    # 留空 = 不落库（只写本地 JSONL 账本）。命令行 --mysql-dsn 优先于
    # 环境变量 SOLGRID_MYSQL_DSN，见 grid_single.build_config。
    mysql_dsn: str = ""

    # 关掉落库的总开关。默认开启，但只有 mysql_dsn 非空时才真正连库，
    # 所以「没配数据库」的机器行为和以前完全一样。
    mysql_enabled: bool = True

    # 成交账本路径（JSONL，一行一笔）。None = 自动推导成 {state_file}.trades.jsonl；
    # 空字符串 = 关闭。
    #
    # 为什么状态文件不够、还要单独一个账本：
    #     state 里只有「当前持仓的档位」，一旦平仓就把这条 delete 掉了，
    #     「这笔是什么时候、以什么价格买、什么价格卖、赚了多少」全部消失。
    #     网页看板要展示的历史成交只能靠账本，不能靠 state 反推。
    journal_file: Optional[str] = None

    # ------------------------- 方向（单向策略专用） -------------------------
    # "long"  只做多：跌了买，涨了卖。现货账户也能跑。
    # "short" 只做空：涨了开空，跌了平空。必须用合约账户。
    # 双向网格 grid_dual.py 忽略这个字段（它同时做两个方向）。
    direction: str = "long"

    # ------------------------- 日志参数 -------------------------
    # 日志目录。相对路径按「进程当前工作目录」解析，systemd 里务必写绝对路径，
    # 否则日志会落到 / 或 /root 这种你根本找不到的地方。
    log_dir: str = "logs"

    # 显式指定日志文件路径。None = 自动用 {log_dir}/{name}.log
    log_file: Optional[str] = None

    # 日志级别：DEBUG / INFO / WARNING / ERROR
    # 回测建议 INFO（能看成交），实盘长跑建议 INFO + 滚动，
    # 排障时临时改 DEBUG（会打出每个 tick 的原始价格）
    log_level: str = "INFO"

    # 单个日志文件的滚动大小与保留份数。10MB * 6 ≈ 60MB 上限，足够一周的量
    log_max_bytes: int = 10 * 1024 * 1024
    log_backup_count: int = 5

    # 是否同时输出到 stdout。systemd 托管建议 True
    log_console: bool = True

    # 每多少个 tick 打一行状态日志。1 = 每个 tick 都打（回测用），
    # 实盘 3 秒一个 tick，设为 20 就是每分钟一行，避免日志刷得太快
    log_every_ticks: int = 1

    # 每多少个 tick 主动落一次盘（除了每笔成交必落盘之外）。
    # 作用是让状态文件里的「最新价 / 浮盈」也定期刷新，重启后能对上账
    snapshot_every: int = 60

    # ------------------------- 派生属性 -------------------------
    @property
    def is_long(self) -> bool:
        """单向策略的方向判断。写成一个属性，避免到处比较字符串。"""
        return self.direction.lower() == "long"

    def resolve_log_file(self, name: str) -> Optional[str]:
        """算出这个策略实例该写哪个日志文件。

        优先级：显式 log_file > log_dir/name.log > 只用控制台。
        把空字符串当作「显式关闭文件日志」，这样调用方可以强制回到纯 stdout 模式
        （比如在 CI 里跑测试，不需要落盘）。
        """
        if self.log_file == "":
            return None
        if self.log_file:
            return self.log_file
        if not self.log_dir:
            return None
        return os.path.join(self.log_dir, f"{name}.log")

    @property
    def total_levels(self) -> int:
        """总档数 = 下方档数 + 基准档 + 上方档数。"""
        return self.grid_count_down + 1 + self.grid_count_up

    @property
    def market_type(self) -> str:
        """由符号推断市场类型：带冒号是合约（含结算币），不带是现货。

        这是 ccxt 的约定（"SOL/USDT:USDT" vs "SOL/USDT"），
        build_ccxt_client 用它决定加载 binanceusdm 还是 binance。
        单独抽成属性，是为了让「同一个判断」只有一个出处——
        以前这段逻辑散在三处，改一次漏一处就会「现货跑了合约接口」。
        """
        return "swap" if ":" in self.symbol else "spot"

    @property
    def is_spot(self) -> bool:
        return self.market_type == "spot"

    @property
    def base_asset(self) -> str:
        """基础币种，如 SOL/USDT:USDT -> SOL。

        单独抽出来是因为「按币种汇总」在 MySQL 里是最常见的查询维度，
        每次用 SUBSTRING_INDEX 现算既慢又容易写错（HYPE 这种多字符币种
        用固定长度截取一定错）。
        """
        return self.symbol.split("/")[0].split(":")[0].upper()

    @property
    def env_kind(self) -> str:
        """运行环境：sandbox（测试网）/ main（主网）。与 dry_run 正交。"""
        return "sandbox" if self.sandbox else "main"

    @property
    def default_instance_key(self) -> str:
        """实例唯一标识：symbol|direction|env|dry。

        为什么不带 pid / 启动时间：
            实例的意义是「同一套配置的连续运行」。重启后必须命中同一行，
            历史成交才能接着往下记；带上 pid 就会每重启一次多一个「新实例」，
            看板上的胜率被切成碎片。
        为什么带 dry：
            同一份配置可能先后跑模拟盘和实盘，两者混在一行里，
            盈亏统计就没法解释。分开记账更诚实。
        """
        return "|".join([
            self.symbol, self.direction, self.env_kind,
            "dry" if self.dry_run else "live",
        ])

    @property
    def instance_slug(self) -> str:
        """文件名安全的短标识，如 SOLUSDTUSDT-long-main-dry。

        只用于日志文件名。保留方向和环境，是为了在一堆日志里
        一眼看出「这份是 BTC 合约做多、主网模拟盘」。
        """
        import re as _re
        sym = _re.sub(r"[^A-Za-z0-9]", "", self.symbol) or "SYM"
        return f"{sym}-{self.direction}-{self.env_kind}-{'dry' if self.dry_run else 'live'}"

    def resolve_journal_file(self) -> Optional[str]:
        """算出成交账本该写哪里。

        默认跟着状态文件走（同名 + .trades.jsonl）：
            状态文件的路径是「每套环境一份」，账本必须跟着它一起分开，
            否则测试网的假成交会混进主网的历史记录里，看板上的胜率就没意义了。
        """
        if self.journal_file is not None:
            return self.journal_file or None   # 空字符串 = 显式关闭
        if not self.state_file:
            return None                        # 不落盘状态时，账本也没地方挂
        return str(self.state_file) + ".trades.jsonl"

    @property
    def max_capital(self) -> float:
        """理论最大资金占用（全部档位都持仓时的名义金额）。"""
        return self.order_notional * self.max_open_levels

    @property
    def mode_label(self) -> str:
        """给日志看的模式标签。

        把「离线 / 模拟盘 / 实盘」和「主网 / 测试网」两个维度合成一个词，
        避免日志里只写「实盘」，事后分不清那 500 笔成交是假钱还是真钱。
        """
        if self.offline:
            return "离线"
        if self.dry_run:
            return "测试网-模拟盘" if self.sandbox else "主网-模拟盘"
        return "测试网-实盘" if self.sandbox else "主网-实盘"

    # ------------------------- 参数自检 -------------------------
    def __post_init__(self) -> None:
        """构造时立刻校验参数。

        为什么要在构造阶段就报错，而不是跑到一半才发现：
            网格的典型致命参数错误（格宽 0、恢复线低于暂停线、方向写错）
            都不会立刻崩，而是在几十分钟后表现为「一直不成交」或「疯狂开合」，
            等你在几千行日志里找到原因，时间已经浪费掉了。
            宁可在启动第一秒就抛异常。
        """
        self.direction = str(self.direction).lower()
        if self.direction not in ("long", "short", "both"):
            raise ValueError(
                f"direction 只能是 'long' / 'short' / 'both'，收到 {self.direction!r}"
            )

        # 现货没有借币做空的通道，卖出只能是「卖掉已有持仓」。
        # 直接拒绝而不是悄悄改成做多：悄悄改会让人以为在跑空单，
        # 实际却在单边买入，等到仓位堆满才发现方向完全反了。
        if self.is_spot and self.direction in ("short", "both"):
            raise ValueError(
                f"现货 {self.symbol} 不能做空（direction={self.direction}）。"
                "现货网格只能做多；要做空请用合约符号，例如 SOL/USDT:USDT"
            )

        # 分段止盈阶梯：必须严格升序、比例合法。
        # 「触发比例 0.1 后面跟 0.05」这种顺序错乱不会报错，只会让第 2 级永远不触发，
        # 表面看是「止盈没生效」，实际是参数写反了——所以在构造时就拦。
        prev_trig = 0.0
        for trig, frac in self.tp_ladder:
            if not (0 < trig < 1):
                raise ValueError(f"分段止盈触发比例必须在 (0,1) 之间，收到 {trig}")
            if trig <= prev_trig:
                raise ValueError(
                    f"分段止盈阶梯必须按触发比例严格升序，{trig} 出现在了 {prev_trig} 之后"
                )
            prev_trig = trig
            if not (0 < frac <= 1):
                raise ValueError(f"分段止盈减仓比例必须在 (0,1] 之间，收到 {frac}")

        # 触发口径：拼错字符串不会报错，只会让 _check_take_profit 走不到任何分支，
        # 表现为「止盈参数填了却没反应」——这种静默失效最难查，构造时就拦。
        self.tp_mode = str(self.tp_mode or "avg").lower()
        if self.tp_mode not in ("avg", "level", "step"):
            raise ValueError(
                f"tp_mode 只能是 'avg' / 'level' / 'step'，收到 {self.tp_mode!r}"
            )
        if not (0 < self.tp_level_pct < 1):
            raise ValueError(f"tp_level_pct 必须在 (0,1) 之间，收到 {self.tp_level_pct}")
        if not (0 < self.tp_step_pct < 1):
            raise ValueError(f"tp_step_pct 必须在 (0,1) 之间，收到 {self.tp_step_pct}")
        if self.tp_step_levels < 1:
            raise ValueError(f"tp_step_levels 至少为 1，收到 {self.tp_step_levels}")

        if self.grid_pct <= 0:
            raise ValueError(f"grid_pct 必须为正数，收到 {self.grid_pct}")
        if self.order_notional <= 0:
            raise ValueError(f"order_notional 必须为正数，收到 {self.order_notional}")
        if self.max_open_levels < 1:
            raise ValueError(f"max_open_levels 至少为 1，收到 {self.max_open_levels}")

        # 闸门参数的一致性检查放在 BuybackGate 里（那里是唯一的真源），
        # 这里只做「明显矛盾」的粗筛，避免把校验规则写两遍、改的时候漏一处。
        if self.monitor_enabled and self.monitor_resume_ratio <= self.monitor_min_sell_ratio:
            raise ValueError(
                f"monitor_resume_ratio({self.monitor_resume_ratio}) 必须大于 "
                f"monitor_min_sell_ratio({self.monitor_min_sell_ratio})，否则闸门会抖动"
            )

        # 硬上限必须大于闸门监管线。反过来的话闸门永远不会先触发，
        # 整套 monitor 逻辑就退化成普通的 max_open_levels，白写。
        if self.monitor_enabled and self.max_open_levels <= self.monitor_buy_trigger:
            raise ValueError(
                f"max_open_levels({self.max_open_levels}) 必须大于 "
                f"monitor_buy_trigger({self.monitor_buy_trigger})，"
                f"否则持仓健康度闸门永远没有机会介入"
            )

        # 格宽低于往返手续费时，每一格成交都是净亏。
        # 这不是「提醒一下」的级别：本项目真实跑过 0.05% 格宽 + 0.05% 费率，
        # 43 笔成交里除 4 笔止盈外全是赔手续费的，所以默认直接拒绝启动。
        #
        # 为什么 fee_rate_auto=True 时这里跳过：此时 self.fee_rate 还只是
        # 兜底值（合约 0.05%），拿它去卡现货（真实 0.2%）会卡错，
        # 拿它去卡 maker 交易所又会误放行。真实费率要到 apply_fee_rate()
        # 里才知道，那里会用同一套判定再查一次。
        if not self.fee_rate_auto:
            self._enforce_fee_floor(self.grid_pct, self.fee_rate)

        # 代理地址写错（比如漏了 http:// ）不会立刻报错，而是每个请求都超时，
        # 表现成「行情一直失败」，排查成本很高，所以在构造阶段就拦下来。
        if self.proxy and not self.proxy.startswith(("http://", "https://", "socks")):
            raise ValueError(
                f"proxy 必须带协议前缀（如 http://127.0.0.1:7890），收到 {self.proxy!r}"
            )
        if not self.exchange:
            raise ValueError("exchange 不能为空，例如 'binance' / 'okx' / 'bybit'")

    def _enforce_fee_floor(self, grid_pct: float, fee_rate: float) -> None:
        """跑一次格宽门槛判定：致命则抛错（除非显式放开），偏薄则告警。

        抽成方法是因为它要被调用两次：
            1) 构造配置时（手填费率，或回测里用固定费率）
            2) 取到交易所真实费率之后（apply_fee_rate）
        两处的判定规则必须完全一致，否则会出现「构造时通过、运行时不通过」
        或者反过来的情况，排查时非常难受。
        """
        level, msg = grid_fee_verdict(grid_pct, fee_rate, self.order_notional)
        log = logging.getLogger("config")
        if level == "fatal":
            if self.allow_thin_grid:
                # 研究/对照实验要的薄格宽：放行，但把话说到位。
                # 用 warning 而不是 info，因为跑完看日志时这行往往是
                # 解释「为什么这组参数全亏」的唯一线索。
                log.warning("已显式允许薄格宽：%s", msg)
                return
            raise ValueError("拒绝启动：" + msg)
        if level == "thin":
            log.warning(msg)

    def apply_fee_rate(self, fee_rate: float, source: str = "exchange") -> None:
        """把真实费率写进配置，并立刻复查格宽门槛。

        为什么要「立刻复查」而不是等下一次循环：
            用户可能手填 0.05% 费率（合约）却跑的是现货，真实费率 0.20%，
            格宽 0.30% 在手填值下是 6× 费率（舒适），在真实值下只有 1.5×
            （低于打平线 0.40%）。只有拿到真值再查，才能拦住这种配置。
        """
        if not fee_rate or float(fee_rate) <= 0:
            return
        self.fee_rate = float(fee_rate)
        self.fee_rate_source = source
        self._enforce_fee_floor(self.grid_pct, self.fee_rate)

    def describe(self) -> List[str]:
        """把关键参数整理成多行文本，供启动横幅统一打印。

        集中在一处的好处：回测报告和实盘日志用的是同一段话，
        看到数字对不上时可以直接确认「两次跑的确实是同一套参数」。
        """
        return [
            f"标的={self.symbol}  交易所={self.exchange}"
            f"{'(测试网)' if self.sandbox else ''}  模式={self.mode_label}"
            f"  方向={self.direction}",
            f"基准价={self.base_price:.4f}  格宽={self.grid_pct * 100:.3f}%  "
            f"档数=下{self.grid_count_down}/上{self.grid_count_up}",
            f"单格金额={self.order_notional:.2f}U  最大档数={self.max_open_levels}  "
            f"理论最大占用={self.max_capital:.2f}U  杠杆={self.leverage}x",
            f"手续费率={self.fee_rate * 100:.4f}%({self.fee_rate_source})  "
            f"往返={self.fee_rate * 200:.4f}%  轮询间隔={self.poll_interval}s",
            f"价格止损={self.stop_loss_pct * 100:.1f}%  整体止盈="
            f"{('%.1f%%' % (self.take_profit_ratio * 100)) if self.take_profit_ratio > 0 else '未启用'}",
        ]


# =============================================================================
# 3. 网格档位计算
# =============================================================================


def build_levels(cfg: GridConfig) -> List[float]:
    """生成升序排列的网格档位价格数组。

    举例（base=150, pct=1%, down=3, up=3）：
        150*0.99^3 = 145.54
        150*0.99^2 = 148.02
        150*0.99^1 = 148.50  <- 注意：0.99^1 其实是 148.5
        150.00              <- 基准档
        151.50
        153.02
        154.54

    返回的数组是从低到高排列的，这样：
        - 索引 i 和 i+1 就是「相邻上下两档」
        - 遍历判断穿越时不用关心方向，统一按索引处理
    """
    levels: List[float] = []
    base = float(cfg.base_price)
    step = float(cfg.grid_pct)

    # 1) 先铺基准价下方的档位。i 从大到小循环，保证结果天然从低到高
    for i in range(cfg.grid_count_down, 0, -1):
        levels.append(base * ((1.0 - step) ** i))

    # 2) 基准价本身也算一档。它既是「下方最后一档的上沿」，也是「上方第一档的下沿」
    levels.append(base)

    # 3) 再铺上方的档位
    for i in range(1, cfg.grid_count_up + 1):
        levels.append(base * ((1.0 + step) ** i))

    # 4) 去重 + 升序 + 统一精度。
    #    参数极端时（比如 grid_pct=0 或者档数超过浮点精度）可能出现重复值，
    #    重复档会导致同一价位触发两次下单，必须防御掉。
    levels = sorted(set(round(x, 8) for x in levels))

    return levels


def crossed_levels(levels: List[float], prev: float, cur: float) -> Tuple[List[int], List[int]]:
    """判断从 prev 到 cur 这一次价格变动，穿过了哪些档位。

    返回 (down_idx, up_idx)：
        down_idx —— 被「向下穿过」的档位索引（价格从上方跌到下方）
        up_idx   —— 被「向上穿过」的档位索引（价格从下方涨到上方）

    为什么用「穿越」而不是「当前价 >= 档位价」来判断？
        如果只看当前价，那么价格停在某一档下方时，每一轮循环都会判定为
        "该档应该买入"，导致同一档被无限重复买入。
        用穿越判断，保证「一次穿越只触发一次成交」，天然幂等。

    为什么用循环遍历而不是二分查找？
        档位数量只有 30 个左右，遍历的开销可以忽略，二分反而容易写出边界 bug。
    """
    down_idx: List[int] = []
    up_idx: List[int] = []

    for i, level in enumerate(levels):
        # 下穿判定：prev 在档位上方「或正好等于档位」，cur 严格低于档位。
        # 这里刻意用 >= 而不是 >，是为了处理「价格正好停在档位线上」的边界：
        # 假设启动时最新价刚好等于基准价（它本身就是一档），下一 tick 直接下跌，
        # 如果写成 prev > level，这一档就永远不会被买入，白丢一次成交机会。
        if prev >= level > cur:
            down_idx.append(i)
        # 上穿判定：同理，prev 在下方或等于档位，cur 严格高于档位
        elif prev <= level < cur:
            up_idx.append(i)

    return down_idx, up_idx


# =============================================================================
# 4. 交易所访问封装
# =============================================================================


def build_ccxt_client(cfg: GridConfig):
    """按配置造一个 ccxt 客户端（只负责「连得上」，不负责下单）。

    抽成独立函数而不是写在 ExchangeClient 里，是因为「启动时自动取最新价」
    也要用同一个连接参数。如果两处各写一份，早晚会出现
    「取价走代理、下单没走代理」这种查半天才发现的鬼问题。
    """
    try:
        import ccxt
    except ImportError:  # pragma: no cover
        raise SystemExit("缺少依赖：请先执行 pip install -r requirements.txt")

    # 现货符号 "SOL/USDT" 不含冒号；合约符号 "SOL/USDT:USDT" 带结算币，含冒号。
    # 用符号自动推断账户类型，避免「跑现货却用了合约接口」报 symbol not found。
    market_type = "swap" if ":" in cfg.symbol else "spot"

    opts: Dict[str, Any] = {
        "enableRateLimit": True,   # 让 ccxt 自动按交易所限制节流，防止被禁 IP
        # 超时给宽一点：测试网和代理链路都更慢，5 秒容易误判成「行情不可用」
        "timeout": 15000 if (cfg.sandbox or cfg.proxy) else 8000,
        "options": {"defaultType": market_type},
    }

    # 代理只走 ccxt 的 proxies 参数。
    # 不要再同时设 httpsProxy / httpProxy —— ccxt 4.x 会直接抛
    # "conflicting proxy settings"，这是踩过的坑。
    if cfg.proxy:
        opts["proxies"] = {"http": cfg.proxy, "https": cfg.proxy}

    # 币安在 ccxt 里拆成三个类：binance(现货为主) / binanceusdm(U 本位合约) /
    # binancecoinm(币本位合约)。合约符号（带冒号）直接用 binanceusdm：
    # 否则 ccxt 会为了加载 spot markets 先去请求 api.binance.com，
    # 而国内被墙的正是这个主机，启动阶段就会无故失败。
    class_name = cfg.exchange
    if class_name == "binance" and market_type == "swap":
        class_name = "binanceusdm"

    exchange_cls = getattr(ccxt, class_name, None)
    if exchange_cls is None:
        raise SystemExit(
            f"ccxt 不认识交易所 {cfg.exchange!r}。可用值举例：binance / okx / bybit / gate"
        )

    # 注意：ccxt 首次调用接口时会自动拉一次 markets（加载所有交易对的精度信息），
    # 这一步比较慢，属于正常现象，只有第一次会这样。
    client = exchange_cls(opts)

    if cfg.sandbox:
        # 把全部端点切到测试网（币安合约 -> testnet.binancefuture.com）。
        # 必须在任何请求之前调用，否则 ccxt 会先按主网加载 markets。
        client.set_sandbox_mode(True)

    return client


def fetch_last_price(cfg: GridConfig, logger: Optional[logging.Logger] = None,
                     retries: int = 3) -> float:
    """拉一次最新成交价，用于 base_price=0 时自动定网格基准价。

    为什么要自动取价：
        网格的档位是围绕基准价铺开的。基准价如果和当前价差太远
        （比如照抄文档里的 150，而实际价是 57），整片网格会落在价格之外，
        策略启动后一单都不成交，日志里只有「价格在区间外，禁止开仓」，
        很容易被误判成「代码坏了」。
    """
    log = logger or logging.getLogger("price")
    last_exc: Optional[Exception] = None

    for attempt in range(1, retries + 1):
        client = None
        try:
            client = build_ccxt_client(cfg)
            # 取最新价本身不需要 markets，但 ccxt 会在请求前自动拉一次。
            # 先用缓存灌进去，这次取价就只剩一个 ticker 请求（~0.1s）。
            try:
                load_markets_cached(
                    client,
                    exchange_id=cfg.exchange,
                    sandbox=cfg.sandbox,
                    market_type=market_type_of(cfg.symbol),
                    refresh=cfg.refresh_markets,
                    log=log,
                )
            except Exception as exc:
                log.warning("行情元数据加载失败，取价改走懒加载: %s", exc)
            ticker = client.fetch_ticker(cfg.symbol)
            price = float(ticker.get("last") or 0.0)
            if price > 0:
                log.info("自动基准价：%s 最新价 %.4f（第 %d 次尝试成功）",
                         cfg.symbol, price, attempt)
                return price
            last_exc = RuntimeError(f"ticker.last 异常: {ticker}")
        except Exception as exc:  # 网络失败很常见（尤其国内直连主网）
            last_exc = exc
            log.warning("取最新价失败（第 %d/%d 次）: %s", attempt, retries, exc)
        finally:
            # ccxt 同步客户端内部用 requests.Session，不显式关闭会留警告
            try:
                if client is not None:
                    client.close()
            except Exception:
                pass

    raise SystemExit(
        f"无法获取 {cfg.symbol} 的最新价：{last_exc}\n"
        f"排查顺序：\n"
        f"  1) 交易所={cfg.exchange} 测试网={cfg.sandbox} 代理={cfg.proxy or '未设置'}\n"
        f"  2) 国内直连币安主网(fapi.binance.com)基本必超时，请加 --proxy 或改用 --sandbox\n"
        f"  3) 合约符号要带结算币：SOL/USDT:USDT（现货是 SOL/USDT）\n"
        f"  4) 测试网端点：curl -s https://testnet.binancefuture.com/fapi/v1/ping"
    )


class ExchangeClient:
    """交易所访问的统一入口。

    把「模拟盘」和「真实盘」的差异全部关在这个类里，策略层只调用
    buy / sell / short / cover 四个方法，完全不用关心底层是模拟还是真实。

    所有下单方法统一返回三元组 (成交数量, 成交均价, 手续费)，方便上层算净盈亏。
    """

    def __init__(self, cfg: GridConfig, logger: logging.Logger):
        self.cfg = cfg
        self.log = logger
        self.dry = bool(cfg.dry_run)
        self.ex = None
        self._mock_price = float(cfg.base_price)  # 无行情源的兜底价格
        self.fees_paid = 0.0                      # 累计手续费，用于最后对账

        if not cfg.offline:
            self._init_exchange()

    # ------------------------- 初始化 -------------------------
    def _init_exchange(self) -> None:
        """创建 ccxt 客户端，并在实盘时注入凭证 + 预设杠杆。"""
        self.ex = build_ccxt_client(self.cfg)

        # 日志里把「连的是哪个所、主网还是测试网」写清楚。
        # 事后复盘时只看成交记录是分不出真钱假钱的，这一行是唯一的线索。
        self.log.info(
            "已连接 %s%s  账户类型=%s  代理=%s",
            self.cfg.exchange,
            "（测试网）" if self.cfg.sandbox else "",
            "swap(合约)" if ":" in self.cfg.symbol else "spot(现货)",
            self.cfg.proxy or "直连",
        )

        # 先把交易对元数据灌进去（优先用磁盘缓存）。
        # 不做这一步的话，主循环第一单的 fetch_ticker 会顺手触发 load_markets，
        # 而 ccxt 那次拉取是在「已经该开始交易了」的时刻发生的，
        # 日志上看就是「启动完成」之后又静默卡了十几秒。
        try:
            load_markets_cached(
                self.ex,
                exchange_id=self.cfg.exchange,
                sandbox=self.cfg.sandbox,
                market_type=market_type_of(self.cfg.symbol),
                refresh=self.cfg.refresh_markets,
                log=self.log,
            )
        except Exception as exc:  # 缓存/网络都不该阻断启动，下单时 ccxt 会自己再试
            self.log.warning("交易对元数据加载失败（改为下单时懒加载）: %s", exc)

        if not self.dry:
            # 实盘才注入凭证；模拟盘不需要，避免密钥泄露风险
            self.ex.apiKey = self.cfg.api_key
            self.ex.secret = self.cfg.api_secret
            if self.cfg.password:
                self.ex.password = self.cfg.password

            # 实盘前置检查：杠杆必须提前设置，否则用的是账户当前杠杆。
            # 现货没有杠杆（1:1 全额），跳过——对现货调 set_leverage
            # 币安会回 -1106「参数错误」，看着像密钥问题，其实是用错了接口。
            if not self.cfg.is_spot:
                try:
                    self.ex.set_leverage(self.cfg.leverage, self.cfg.symbol)
                except Exception as exc:  # 不同交易所 / 不同持仓模式，接口签名不一样
                    self.log.warning("设置杠杆失败（请手动在网页端确认）: %s", exc)

    # ------------------------- 行情 -------------------------
    def last_price(self) -> float:
        """获取最新成交价。

        模拟盘也优先用真实行情（公共接口不需要 API key），
        这样 dry_run 跑出来的盈亏才有参考价值。
        完全离线时才退化为几何随机游走。
        """
        if self.ex is not None:
            try:
                ticker = self.ex.fetch_ticker(self.cfg.symbol)
                price = float(ticker["last"])
                if price > 0:
                    self._mock_price = price  # 同步给兜底逻辑，保证起点一致
                    return price
            except Exception as exc:
                # 网络抖动很常见，不要因为一次失败就退出进程。
                # 但必须说清楚「接下来用的是本地随机数」，否则用户会以为
                # 屏幕上跳的价格是真实行情，把模拟盘的盈亏当成有意义的结论。
                self.log.warning("行情获取失败，本轮改用本地模拟价格（模拟盘，盈亏无参考价值）: %s", exc)

        # 【重要保护】实盘模式下绝对不能退化成模拟价格。
        # 如果这里悄悄用一个随机数当价格，策略就会拿着假价格去真实下单，
        # 相当于闭着眼睛乱开仓，几分钟就能把账户打穿。
        # 所以实盘时直接抛异常，由 run() 里的重试逻辑处理（跳过这一轮，不下单）。
        if not self.dry:
            raise RuntimeError("行情源不可用，实盘模式下拒绝使用模拟价格（本轮跳过）")

        # 兜底：对数随机游走，波动率取 0.15%/步，只用于离线自测和模拟盘。
        # 这里的随机数是「合成的」，不是任何真实市场数据。
        self._mock_price *= 1.0 + random.gauss(0.0, 0.0015)
        if self.cfg.offline:
            # 离线模式每一轮都会走到这里，用 DEBUG 级别避免刷屏
            self.log.debug("离线模式，生成本地模拟价 %.4f", self._mock_price)
        return self._mock_price

    # ------------------------- 下单 -------------------------
    def _order_params(self, side: str) -> Dict[str, Any]:
        """构造下单的额外参数。

        双向持仓（hedge mode）下，交易所要求每张单明确归属 LONG 还是 SHORT，
        否则会报 "position side does not match"。单向持仓模式下不需要传。
        """
        if not self.cfg.hedge_mode:
            return {}
        # 开多为 LONG，开空为 SHORT；平仓用 reduceOnly 让交易所自动认方向
        return {"positionSide": "LONG" if side == "buy" else "SHORT"}

    def _market_order(self, side: str, qty: float, ref_price: float,
                      reduce_only: bool = False) -> Tuple[float, float, float]:
        """市价单的统一实现（真实下单或模拟成交）。

        参数：
            side        "buy" / "sell"
            qty         基础币数量（SOL 个数），不是 USDT 金额
            ref_price   参考价，模拟成交和手续费计算都基于它
            reduce_only 是否只减仓（平仓单建议置 True，防止方向搞反变成开新仓）

        返回：(实际成交数量, 实际成交均价, 手续费)
        """
        # ---------- 模拟盘：按参考价直接成交，并按费率扣手续费 ----------
        if self.dry:
            fee = qty * ref_price * self.cfg.fee_rate
            self.fees_paid += fee
            return qty, ref_price, fee

        # ---------- 实盘：按交易所精度取整后下单 ----------
        try:
            qty = float(self.ex.amount_to_precision(self.cfg.symbol, qty))
        except Exception:
            # 某些交易所 / 某些 symbol 拿不到精度定义，退化为保留 3 位小数
            qty = round(qty, 3)

        if qty <= 0:
            self.log.error("下单数量取整后为 0，已跳过（单格金额太小）")
            return 0.0, ref_price, 0.0

        params = self._order_params(side)
        if reduce_only:
            params["reduceOnly"] = True

        order = self.ex.create_order(self.cfg.symbol, "market", side, qty, None, params)

        # 市价单返回后，filled/average 个别交易所可能为空，做兼容取值
        filled = float(order.get("filled") or qty)
        avg = float(order.get("average") or order.get("price") or ref_price)
        fee_info = order.get("fee") or {}
        fee = float(fee_info.get("cost") or filled * avg * self.cfg.fee_rate)
        self.fees_paid += fee

        return filled, avg, fee

    def buy(self, notional: float, ref_price: float) -> Tuple[float, float, float]:
        """市价买入 notional 个 USDT 的现货/多头合约。"""
        qty = notional / ref_price  # 名义金额换算成币数量
        return self._market_order("buy", qty, ref_price)

    def sell(self, qty: float, ref_price: float) -> Tuple[float, float, float]:
        """市价卖出 qty 个币（平多）。"""
        return self._market_order("sell", qty, ref_price, reduce_only=True)

    def short(self, notional: float, ref_price: float) -> Tuple[float, float, float]:
        """市价开空 notional 个 USDT 的空头合约。"""
        qty = notional / ref_price
        return self._market_order("sell", qty, ref_price)

    def cover(self, qty: float, ref_price: float) -> Tuple[float, float, float]:
        """市价买入平空。"""
        return self._market_order("buy", qty, ref_price, reduce_only=True)


# =============================================================================
# 5. 状态持久化
# =============================================================================


class StateStore:
    """极简状态存储（json 落盘）。

    网格策略最怕的事情是「进程重启后忘记自己持有哪些档」：
    重启后如果误以为空仓，就会在同一档重复买入，仓位越滚越大，
    最后在单边下跌里被爆仓。所以每笔成交后都立刻把状态写盘。

    写盘用「临时文件 + os.replace 原子替换」：
    直接写原文件的话，如果写到一半断电，文件会变成半截 JSON，
    下次启动直接解析失败（状态全丢）。
    """

    def __init__(self, path: Optional[str]):
        self.path = path

    def save(self, data: Dict[str, Any]) -> None:
        """原子写入状态文件。path 为 None 时什么都不做（纯内存模式）。"""
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)  # 同一文件系统内的 replace 是原子操作

    def load(self) -> Dict[str, Any]:
        """读取状态文件。文件不存在或损坏时返回空字典（按空仓启动）。"""
        if not self.path or not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (json.JSONDecodeError, OSError) as exc:
            logging.warning("状态文件损坏或不可读，按空仓启动: %s", exc)
            return {}


# =============================================================================
# 6. 小工具
# =============================================================================


def append_trade_journal(path: Optional[str], record: Dict[str, Any]) -> None:
    """把一笔成交追加到 JSONL 账本（一行一个 JSON 对象）。

    为什么用 JSONL 而不是一个大 JSON 数组：
        数组要读全量、改全量、写全量，进程随时被杀就会写坏；
        JSONL 只要 O_APPEND 追加一行，历史部分永远不会被改写，
        看板按行读最后 N 行就够了，不需要加载整份历史。

    为什么所有异常都吞掉、只打 warning：
        记账是「附加功能」，下单才是主流程。磁盘满 / 权限错的时候，
        宁可丢一行审计记录，也不能让正在进行的交易循环崩掉。
    """
    if not path:
        return
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except (OSError, TypeError, ValueError) as exc:
        logging.getLogger("journal").warning("写成交账本失败（不影响交易）: %s", exc)


def pnl_ratio(net_pnl: float, capital_base: float) -> float:
    """计算净收益率（用于止盈止损判断）。分母为 0 时返回 0，避免除零崩溃。"""
    if capital_base <= 0:
        return 0.0
    return net_pnl / capital_base


def fmt_money(value: float) -> str:
    """金额格式化，带正负号，方便日志里一眼看出盈亏方向。"""
    return f"{'+' if value >= 0 else ''}{value:,.2f}"


def safe_div(a: float, b: float, default: float = 0.0) -> float:
    """安全除法。价格、数量这类外部输入为 0 的情况必须防御。"""
    return a / b if b else default


def now_str() -> str:
    """当前时间字符串（秒精度）。日志前缀、文件名、报告头都用它。"""
    return time.strftime(LOG_TIME_FMT)


def position_unrealized(positions: Dict[str, Any], price: float, is_long: bool) -> float:
    """按方向计算全部持仓的浮动盈亏。

    做多的浮盈是 (现价 - 成本) * 数量；做空正好反过来。
    把这个符号收在一个函数里，是为了避免「某处忘了取反」——
    这类符号错误在回测里表现为「明明亏钱却显示盈利」，极难发现。
    """
    total = 0.0
    for pos in positions.values():
        diff = (price - pos["entry"]) if is_long else (pos["entry"] - price)
        total += diff * pos["qty"]
    return total


def position_cost(positions: Dict[str, Any]) -> float:
    """全部持仓的成本（按成交均价 × 数量，做多做空都一样）。"""
    return sum(p["entry"] * p["qty"] for p in positions.values())


def positions_weighted_entry(positions: Dict[str, Any]) -> float:
    """持仓的加权平均开仓价（按数量加权）。没有持仓时返回 0。"""
    qty = sum(float(p["qty"]) for p in positions.values())
    if qty <= 0:
        return 0.0
    return sum(float(p["entry"]) * float(p["qty"]) for p in positions.values()) / qty


def position_unrealized_ratio(positions: Dict[str, Any], price: float,
                              is_long: bool) -> float:
    """整体浮盈率 = 浮动盈亏 / 持仓成本，用于分段止盈的触发判断。

    分母刻意用「持仓成本」而不是「保证金」：
        成本是这笔仓位实际压进去多少钱，与杠杆无关；
        拿保证金当分母的话，3 倍杠杆下的 5% 浮盈会显示成 15%，
        阶梯触发点整体前移三倍，等于参数全部失真。
    """
    cost = position_cost(positions)
    if cost <= 0:
        return 0.0
    return position_unrealized(positions, price, is_long) / cost


def parse_tp_ladder(spec: str) -> Tuple[Tuple[float, float], ...]:
    """把 "5:30,10:30,15:100" 解析成 ((0.05, 0.3), (0.1, 0.3), (0.15, 1.0))。

    为什么用「百分比:百分比」这种写法而不是 JSON：
        页面上只有一个输入框，用户会直接敲 "5:30"；让人写
        [{"trig":0.05,"frac":0.3}] 只会让这个功能没人用。
        冒号和逗号在命令行、URL、systemd 单元里都不需要转义。
    容错：全角逗号/分号/百分号、多余空格都能吃下去。
    排序：按触发比例升序（顺序写反了也能用，但重复值会由 GridConfig 拒绝）。
    """
    text = (spec or "").strip()
    if not text:
        return ()
    out: List[Tuple[float, float]] = []
    for chunk in text.replace("；", ";").replace("，", ",").replace("、", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.replace("：", ":").split(":")
        if len(parts) != 2:
            raise ValueError(f"分段止盈格式应为 '浮盈%:减仓%'，收到 {chunk!r}")
        try:
            trig = float(parts[0].strip().rstrip("%")) / 100.0
            frac = float(parts[1].strip().rstrip("%")) / 100.0
        except ValueError:
            raise ValueError(f"分段止盈里的数字解析失败：{chunk!r}") from None
        out.append((round(trig, 8), round(frac, 8)))
    out.sort(key=lambda item: item[0])
    return tuple(out)


def format_tp_ladder(ladder: Tuple[Tuple[float, float], ...]) -> str:
    """反向格式化，给页面回显用：((0.05,0.3),) -> "5:30"。"""
    return ",".join(f"{trig * 100:g}:{frac * 100:g}" for trig, frac in ladder)


def summarize(positions: Dict[str, Any], realized: float, fees: float,
              price: float, is_long: bool) -> Dict[str, float]:
    """生成一份账户摘要（浮盈、成本、总净额、费率占比）。

    实盘退出、回测收尾、监控面板都调用它，保证「同一个数字在三处显示一致」。
    """
    unreal = position_unrealized(positions, price, is_long)
    cost = position_cost(positions)
    return {
        "open_levels": float(len(positions)),
        "cost": cost,
        "unrealized": unreal,
        "realized": realized,
        "total": realized + unreal,
        "fees": fees,
    }


def format_summary(s: Dict[str, float]) -> str:
    """把摘要压成一行，用于日志/控制台输出。"""
    return (
        f"持仓 {int(s['open_levels'])} 档 | 成本 {s['cost']:.2f}U | "
        f"浮盈 {fmt_money(s['unrealized'])} | 已实现 {fmt_money(s['realized'])} | "
        f"合计 {fmt_money(s['total'])} | 手续费 {s['fees']:.2f}U"
    )
