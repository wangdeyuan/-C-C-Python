# -*- coding: utf-8 -*-
"""
storage.py — MySQL 落库层（多实例共用一份 schema）
================================================================================

职责边界：
    本模块只负责「把策略已经算好的事实写进 MySQL」，不参与任何交易决策。
    所有方法都吞异常：数据库挂了也必须让网格继续跑完这个 tick。
    这是和 append_trade_journal 完全一致的设计取向——记账是附加功能，
    下单才是主流程。

为什么不用 ORM：
    这里只有 6 张表、10 来条 SQL，引 SQLAlchemy 会让部署多一个重依赖，
    而且策略进程是长驻的，ORM 的 session 生命周期比裸连接更容易出
    "connection closed" 这类问题。裸 SQL + 一个连接 + 出错重连最稳。

连接策略：
    每个进程持有 1 条连接，写之前 ping(reconnect=True)。
    策略是单线程写（监控线程只读内存），所以不需要连接池。
    看板是另一个进程，用 MySQLReader 单独开只读连接。

故障策略（熔断）：
    连续失败 3 次 → 暂停 60 秒，期间所有写入直接丢弃并只打一行日志。
    不这样做的话，MySQL 挂掉时每个 tick 都要等一次 connect timeout，
    3 秒的轮询会被拖成 10 秒，网格直接失去时效性。

配置：
    优先读环境变量 SOLGRID_MYSQL_DSN，格式
        mysql://user:password@host:3306/solgrid
    也可以由命令行 --mysql-dsn 显式传入。
    没配置 = 不落库（只写本地 JSONL 账本），不会报错。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urlparse

# pymysql 只在真正启用 MySQL 时才导入：
# 没装 pymysql 的机器仍然可以跑纯本地模式，不应该因为缺一个可选依赖就起不来。
try:  # pragma: no cover - 取决于部署环境
    import pymysql
    from pymysql.cursors import DictCursor
except Exception:  # pragma: no cover
    pymysql = None
    DictCursor = None

ENV_DSN = "SOLGRID_MYSQL_DSN"

# 表前缀。固定 sg_，但保留参数是为了将来一个库里放多个策略时能区分
DEFAULT_PREFIX = "sg_"

# 熔断参数
FAIL_THRESHOLD = 3          # 连续失败多少次后熔断
BACKOFF_SEC = 60.0          # 熔断时长
CONNECT_TIMEOUT = 3         # 秒。必须短，否则 MySQL 宕机会拖死交易循环
READ_TIMEOUT = 8

SCHEMA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")


# =============================================================================
# DSN 解析
# =============================================================================


def parse_dsn(dsn: str) -> Dict[str, Any]:
    """把 mysql://user:pass@host:port/db 拆成 pymysql 的参数。

    为什么不用 pymysql 自己的 connect(dsn)：
        pymysql 不接受 URL，它只接受关键字参数。而 URL 是最容易
        从环境变量、docker compose、云厂商控制台里复制粘贴的格式。

    密码里可能有 @ : / 等字符，必须先 unquote 再判断。
    这里刻意不支持 unix_socket：本项目的部署形态是「同机 TCP」，
    多一种连接方式就多一类排查不到的问题。
    """
    if not dsn:
        raise ValueError("DSN 为空")
    parsed = urlparse(dsn if "://" in dsn else f"mysql://{dsn}")
    if parsed.scheme not in ("mysql", "mysql+pymysql"):
        raise ValueError(f"只支持 mysql:// 协议，收到 {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError("DSN 缺少主机名")
    db = (parsed.path or "").lstrip("/")
    if not db:
        raise ValueError("DSN 缺少数据库名，形如 mysql://user:pass@host:3306/solgrid")
    return {
        "host": parsed.hostname,
        "port": int(parsed.port or 3306),
        "user": unquote(parsed.username or "root"),
        "password": unquote(parsed.password or ""),
        "database": db,
    }


def dsn_from_env() -> str:
    return os.getenv(ENV_DSN, "").strip()


def mask_dsn(dsn: str) -> str:
    """给日志用的脱敏 DSN：只保留 用户@主机:端口/库。

    密码绝不能进日志。日志文件会被打包发给别人排查问题，
    或者留在服务器上被 journalctl 收走，等于把密码写进了另一个地方。
    """
    try:
        info = parse_dsn(dsn)
    except ValueError:
        return "<非法 DSN>"
    return f"{info['user']}@{info['host']}:{info['port']}/{info['database']}"


# =============================================================================
# 建表
# =============================================================================


def _strip_comments(sql: str) -> str:
    """去掉整行的 -- 注释。

    只去「整行注释」而不是任意位置的 --：
    SQL 里没有字符串包含 --，但保持规则简单，出问题时容易判断。
    """
    lines = []
    for line in sql.splitlines():
        if line.lstrip().startswith("--"):
            continue
        lines.append(line)
    return "\n".join(lines)


def load_schema_statements(prefix: str = DEFAULT_PREFIX) -> List[str]:
    """把 schema.sql 拆成一条条可执行语句。

    为什么不在 Python 里内联 DDL：
        表结构是给人看的文档，也是 DBA 手工建表时要执行的脚本。
        只有一个出处（schema.sql）才不会出现「代码建的表和文档不一样」。
    """
    with open(SCHEMA_FILE, "r", encoding="utf-8") as fh:
        raw = fh.read()
    body = _strip_comments(raw)
    stmts = [s.strip() for s in body.split(";")]
    stmts = [s for s in stmts if s]
    if prefix != DEFAULT_PREFIX:
        # 换前缀时替换 sg_ 开头的标识符。用 \b 边界避免误伤 sg_state 里的字段名
        stmts = [re.sub(r"\bsg_", prefix, s) for s in stmts]
        stmts = [s.replace("`solgrid`", "`solgrid`") for s in stmts]
    return stmts


class MySQLStorage:
    """策略进程用的写入端。所有方法都不抛异常。"""

    def __init__(
        self,
        dsn: str = "",
        *,
        logger: Optional[logging.Logger] = None,
        prefix: str = DEFAULT_PREFIX,
        auto_schema: bool = True,
    ):
        self.dsn = (dsn or "").strip()
        self.prefix = prefix
        self.log = logger or logging.getLogger("mysql")
        self.enabled = bool(self.dsn)
        self.instance_id: Optional[int] = None
        self.instance_key = ""

        self._cfg: Dict[str, Any] = {}
        self._conn = None
        self._lock = threading.Lock()
        self._fail_streak = 0
        self._backoff_until = 0.0
        self._warned = False
        self._closed = False

        if not self.enabled:
            return
        if pymysql is None:
            self.enabled = False
            self.log.warning("[MySQL] 未安装 pymysql，落库已关闭（pip install pymysql）")
            return
        try:
            self._cfg = parse_dsn(self.dsn)
        except ValueError as exc:
            self.enabled = False
            self.log.error("[MySQL] DSN 非法，落库已关闭：%s", exc)
            return
        self.log.info("[MySQL] 落库已启用：%s", mask_dsn(self.dsn))
        if auto_schema:
            self.ensure_schema()

    # ---------------------------------------------------------------- 连接
    def _connect(self, with_db: bool = True):
        cfg = dict(self._cfg)
        if not with_db:
            cfg.pop("database")
        return pymysql.connect(
            **cfg,
            charset="utf8mb4",
            autocommit=True,
            connect_timeout=CONNECT_TIMEOUT,
            read_timeout=READ_TIMEOUT,
            write_timeout=READ_TIMEOUT,
            cursorclass=DictCursor,
        )

    def _healthy(self) -> bool:
        if not self.enabled or self._closed:
            return False
        if time.time() < self._backoff_until:
            return False
        return True

    def _note_failure(self, exc: Exception) -> None:
        self._fail_streak += 1
        if self._fail_streak >= FAIL_THRESHOLD:
            # 熔断期间不再逐次打日志，否则断网时日志会被同一句话刷满
            self._backoff_until = time.time() + BACKOFF_SEC
            if not self._warned:
                self.log.warning(
                    "[MySQL] 连续失败 %d 次，暂停写入 %.0fs（交易继续，不影响下单）：%s",
                    self._fail_streak, BACKOFF_SEC, exc,
                )
                self._warned = True
        else:
            self.log.warning("[MySQL] 写入失败（第 %d 次，将重试）：%s", self._fail_streak, exc)
        self._close_quietly()

    def _ok(self) -> None:
        if self._fail_streak or self._warned:
            self.log.info("[MySQL] 写入已恢复")
        self._fail_streak = 0
        self._backoff_until = 0.0
        self._warned = False

    def _close_quietly(self) -> None:
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass
        self._conn = None

    def _cursor(self):
        """取一个可用连接，必要时重连。调用方负责提交（autocommit 已开）。"""
        if self._conn is None:
            self._conn = self._connect()
        else:
            try:
                self._conn.ping(reconnect=True)
            except Exception:
                self._close_quietly()
                self._conn = self._connect()
        return self._conn.cursor()

    def _run(self, fn, *, what: str):
        """统一包裹：限流 → 执行 → 失败熔断。任何情况下都不向上抛。

        锁不在这里加：具体方法内部要按「一次原子操作」的粒度加锁，
        在这里统一加会让「注册后再查 id」这种两步操作暴露给别的线程。
        """
        if not self._healthy():
            return None
        try:
            result = fn()
            self._ok()
            return result
        except Exception as exc:  # pymysql 的异常类型很多，统一兜住
            self._note_failure(exc)
            return None

    # ---------------------------------------------------------------- 建表
    def ensure_schema(self) -> bool:
        """建库 + 建表 + 建视图，幂等。

        为什么要先连「不带库」的连接：
            第一次部署时 solgrid 这个库还不存在，带着 database 参数连
            会直接报 Unknown database。先建库再切库是唯一顺序。
            如果账号没有 CREATE DATABASE 权限，就退化成「直接连库」，
            库由 DBA 事先建好——两种部署形态都支持。
        """
        def work():
            if pymysql is None:
                return False
            try:
                boot = self._connect(with_db=False)
            except Exception:
                boot = None
            if boot is not None:
                try:
                    with boot.cursor() as cur:
                        cur.execute(
                            "CREATE DATABASE IF NOT EXISTS `{}` DEFAULT CHARACTER SET "
                            "utf8mb4 COLLATE utf8mb4_general_ci".format(self._cfg["database"])
                        )
                finally:
                    boot.close()
            conn = self._connect()
            try:
                with conn.cursor() as cur:
                    for stmt in load_schema_statements(self.prefix):
                        # schema.sql 里的 USE 由连接串代替，执行也没问题，
                        # 但库名可能被改过，所以跳过它，避免连错库。
                        if stmt.lower().lstrip().startswith("use "):
                            continue
                        if stmt.lower().lstrip().startswith("create database"):
                            continue
                        cur.execute(stmt)
            finally:
                conn.close()
            return True

        ok = self._run(work, what="ensure_schema")
        if ok:
            self.log.info("[MySQL] 表结构已就绪（%s，前缀 %s）", self._cfg.get("database"), self.prefix)
        return bool(ok)

    # ---------------------------------------------------------------- 实例
    def register(self, meta: Dict[str, Any]) -> Optional[int]:
        """注册/更新实例，返回 instance_id。

        同一 instance_key 重启时更新为「新的这次运行」：
            started_at 刷新、stopped_at 清空、status=running。
            历史成交不删——它们是按 instance_id 挂的，id 不变就连续。
        """
        if not self._healthy():
            return None
        p = self.prefix
        cols = (
            "instance_key", "symbol", "base_asset", "market", "direction",
            "exchange", "env", "dry_run", "mode_label", "status", "pid",
            "base_price", "grid_pct", "order_notional", "max_levels", "leverage",
            "tp_mode", "tp_ladder", "config_json", "started_at", "last_heartbeat",
        )
        vals = [
            meta.get("instance_key", ""), meta.get("symbol", ""),
            meta.get("base_asset", ""), meta.get("market", "swap"),
            meta.get("direction", "long"), meta.get("exchange", "binance"),
            meta.get("env", "main"), 1 if meta.get("dry_run", True) else 0,
            meta.get("mode_label", ""), "running", int(meta.get("pid") or 0),
            float(meta.get("base_price") or 0), float(meta.get("grid_pct") or 0),
            float(meta.get("order_notional") or 0), int(meta.get("max_levels") or 0),
            int(meta.get("leverage") or 1), meta.get("tp_mode", "avg"),
            meta.get("tp_ladder", ""),
            json.dumps(meta.get("config") or {}, ensure_ascii=False, default=str),
            _dt_now(), _dt_now(),
        ]
        sql = (
            f"INSERT INTO `{p}instance` ({','.join('`%s`' % c for c in cols)}) "
            f"VALUES ({','.join(['%s'] * len(cols))}) "
            "ON DUPLICATE KEY UPDATE "
            "`status`='running', `pid`=VALUES(`pid`), `base_price`=VALUES(`base_price`), "
            "`grid_pct`=VALUES(`grid_pct`), `order_notional`=VALUES(`order_notional`), "
            "`max_levels`=VALUES(`max_levels`), `leverage`=VALUES(`leverage`), "
            "`tp_mode`=VALUES(`tp_mode`), `tp_ladder`=VALUES(`tp_ladder`), "
            "`config_json`=VALUES(`config_json`), `started_at`=VALUES(`started_at`), "
            "`stopped_at`=NULL, `last_heartbeat`=VALUES(`last_heartbeat`), "
            "`mode_label`=VALUES(`mode_label`), `dry_run`=VALUES(`dry_run`)"
        )

        def work():
            with self._lock:
                with self._connect_cursor() as cur:
                    cur.execute(sql, vals)
                    cur.execute(
                        f"SELECT `id` FROM `{p}instance` WHERE `instance_key`=%s",
                        (meta.get("instance_key", ""),),
                    )
                    row = cur.fetchone()
            return int(row["id"]) if row else None

        iid = self._run(work, what="register")
        if iid:
            self.instance_id = iid
            self.instance_key = str(meta.get("instance_key", ""))
        return iid

    @contextlib.contextmanager
    def _connect_cursor(self):
        """取一个 cursor 并在结束时关闭（连接保留，供下次复用）。

        调用方负责在 self._lock 内使用，避免两个线程同时往同一条连接发语句
        ——pymysql 的连接不是线程安全的，混用会导致「命令不同步」。
        """
        cur = self._cursor()
        try:
            yield cur
        finally:
            try:
                cur.close()
            except Exception:
                pass

    # ---------------------------------------------------------------- 状态
    def save_state(self, snap: Dict[str, Any]) -> None:
        """覆盖写当前状态快照。snap 由调用方整理好，字段名见 schema。"""
        if not self.instance_id:
            return
        p = self.prefix
        cols = ("price", "open_levels", "peak_levels", "open_count", "close_count",
                "realized_pnl", "unrealized_pnl", "net_pnl", "fees", "position_cost",
                "tp_closes", "drawdown_pct", "tick", "stopped", "stop_reason")
        vals = [snap.get(c, 0) for c in cols]
        updates = ", ".join(f"`{c}`=VALUES(`{c}`)" for c in cols)
        sql = (
            f"INSERT INTO `{p}state` (`instance_id`,{','.join('`%s`' % c for c in cols)},`updated_at`) "
            f"VALUES (%s,{','.join(['%s'] * len(cols))},%s) "
            f"ON DUPLICATE KEY UPDATE {updates}, `updated_at`=VALUES(`updated_at`)"
        )

        def work():
            with self._lock:
                with self._connect_cursor() as cur:
                    cur.execute(sql, [self.instance_id] + vals + [_dt_now()])
                    cur.execute(
                        f"UPDATE `{p}instance` SET `last_heartbeat`=%s, `status`='running' "
                        "WHERE `id`=%s",
                        (_dt_now(), self.instance_id),
                    )

        self._run(work, what="save_state")

    # ---------------------------------------------------------------- 持仓
    def save_positions(self, positions: Dict[str, Any]) -> None:
        """整表替换该实例的持仓。

        为什么用「删了重插」而不是逐档 upsert：
            平仓的档要消失，逐档 upsert 还得再算一次差集；
            档数上限 60，整替的代价比维护差集更低，且不会残留幽灵档。
            放在一个事务里，避免看板读到「删完还没插」的空仓瞬间。
        """
        if not self.instance_id:
            return
        p = self.prefix
        rows = []
        now = _dt_now()
        for idx, pos in (positions or {}).items():
            try:
                rows.append((
                    self.instance_id, int(idx),
                    float(pos.get("qty") or 0), float(pos.get("entry") or 0),
                    float(pos.get("notional") or 0), float(pos.get("fee") or 0),
                    int(pos.get("tick") or 0), now,
                ))
            except (TypeError, ValueError):
                continue

        def work():
            with self._lock:
                conn = self._cursor().connection
                cur = conn.cursor()
                try:
                    conn.begin()        # autocommit=True 下显式开事务
                    cur.execute(
                        f"DELETE FROM `{p}position` WHERE `instance_id`=%s",
                        (self.instance_id,),
                    )
                    if rows:
                        cur.executemany(
                            f"INSERT INTO `{p}position` (`instance_id`,`level_idx`,`qty`,"
                            "`entry_price`,`notional`,`fee`,`opened_tick`,`opened_at`,`updated_at`) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            [r + (now,) for r in rows],
                        )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    cur.close()
            return True

        self._run(work, what="save_positions")

    # ---------------------------------------------------------------- 成交
    def add_trade(self, rec: Dict[str, Any]) -> None:
        """写入一笔成交。INSERT IGNORE + 唯一键做幂等。"""
        if not self.instance_id:
            return
        p = self.prefix
        sql = (
            f"INSERT IGNORE INTO `{p}trade` (`instance_id`,`trade_ts`,`ts_epoch`,`action`,"
            "`direction`,`level_idx`,`price`,`qty`,`notional`,`fee`,`pnl`,`entry_price`,"
            "`reason`,`symbol`,`market`) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
        )
        price = float(rec.get("price") or 0)
        qty = float(rec.get("qty") or 0)
        params = (
            self.instance_id,
            _dt_from_epoch(rec.get("epoch")),
            float(rec.get("epoch") or time.time()),
            str(rec.get("action") or "open"),
            str(rec.get("direction") or "long"),
            int(rec.get("level") or 0),
            price, qty, price * qty,
            float(rec.get("fee") or 0), float(rec.get("pnl") or 0),
            rec.get("entry"),
            str(rec.get("reason") or "")[:64],
            str(rec.get("symbol") or ""), str(rec.get("market") or "swap"),
        )

        def work():
            with self._lock:
                with self._connect_cursor() as cur:
                    cur.execute(sql, params)

        self._run(work, what="add_trade")

    # ---------------------------------------------------------------- 净值
    def add_equity(self, snap: Dict[str, Any]) -> None:
        if not self.instance_id:
            return
        p = self.prefix
        sql = (
            f"INSERT INTO `{p}equity` (`instance_id`,`snap_ts`,`ts_epoch`,`price`,"
            "`realized_pnl`,`unrealized_pnl`,`net_pnl`,`open_levels`,`drawdown_pct`) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)"
        )
        now_epoch = time.time()
        params = (
            self.instance_id, _dt_from_epoch(now_epoch), now_epoch,
            float(snap.get("price") or 0), float(snap.get("realized_pnl") or 0),
            float(snap.get("unrealized_pnl") or 0), float(snap.get("net_pnl") or 0),
            int(snap.get("open_levels") or 0), float(snap.get("drawdown_pct") or 0),
        )

        def work():
            with self._lock:
                with self._connect_cursor() as cur:
                    cur.execute(sql, params)

        self._run(work, what="add_equity")

    # ---------------------------------------------------------------- 事件
    def event(self, kind: str, message: str, level: str = "info") -> None:
        if not self.enabled or not self.instance_id:
            return
        self._insert_event(self.instance_id, kind, message, level)

    def _insert_event(self, instance_id: Optional[int], kind: str, message: str,
                      level: str) -> None:
        p = self.prefix
        sql = (
            f"INSERT INTO `{p}event` (`instance_id`,`evt_ts`,`level`,`kind`,`message`) "
            "VALUES (%s,%s,%s,%s,%s)"
        )
        params = (instance_id, _dt_now(), level, kind[:32], message[:512])

        def work():
            with self._lock:
                with self._connect_cursor() as cur:
                    cur.execute(sql, params)

        self._run(work, what="event")

    # ---------------------------------------------------------------- 结束
    def mark_instance(self, instance_key: str, status: str, reason: str = "") -> None:
        """按 instance_key 直接改状态。给管理器用（它拿不到子进程的 instance_id）。

        为什么管理器要越权改子进程的行：
            Windows 上 terminate() 是硬杀，子进程没有机会执行 finally；
            即使 Linux 上 SIGTERM 被正确处理，也要防止「子进程卡在网络请求里
            20 秒没退出」。管理器兜这一刀，页面才不会一直显示「运行中」。
        """
        if not self.enabled or not instance_key:
            return
        p = self.prefix
        now = _dt_now()

        def work():
            with self._lock:
                with self._connect_cursor() as cur:
                    cur.execute(
                        f"SELECT `id`, `status` FROM `{p}instance` WHERE `instance_key`=%s",
                        (instance_key,),
                    )
                    row = cur.fetchone()
                    cur.execute(
                        f"UPDATE `{p}instance` SET `status`=%s, `stopped_at`=%s, "
                        "`last_heartbeat`=%s WHERE `instance_key`=%s",
                        (status, now, now, instance_key),
                    )
                    # 子进程正常退出时已经写过一条 stop 事件，这里只在
                    # 「原状态还不是 stopped」时补写，避免同一路实例
                    # 在事件表里留下两条一模一样的停止记录。
                    if row and reason and row.get("status") != status:
                        cur.execute(
                            f"INSERT INTO `{p}event` (`instance_id`,`evt_ts`,`level`,"
                            "`kind`,`message`) VALUES (%s,%s,%s,%s,%s)",
                            (row["id"], now, "info", "stop", reason[:512]),
                        )
            return True

        self._run(work, what="mark_instance")

    def manager_event(self, kind: str, message: str, level: str = "info") -> None:
        """管理器级事件（instance_id 为 NULL）。"""
        if not self.enabled:
            return
        self._insert_event(None, kind, message, level)

    def finish(self, status: str = "stopped", reason: str = "") -> None:
        """标记实例结束。进程正常退出/异常退出都要调用。"""
        if not self.instance_id:
            return
        p = self.prefix
        sql = (
            f"UPDATE `{p}instance` SET `status`=%s, `stopped_at`=%s, `last_heartbeat`=%s "
            "WHERE `id`=%s"
        )
        params = (status, _dt_now(), _dt_now(), self.instance_id)

        def work():
            with self._lock:
                with self._connect_cursor() as cur:
                    cur.execute(sql, params)
            return True

        if self._run(work, what="finish") and reason:
            self._insert_event(self.instance_id, "stop", reason, "info")

    def close(self) -> None:
        self._closed = True
        self._close_quietly()

    # ---------------------------------------------------------------- 心跳
    def heartbeat(self) -> None:
        """轻量心跳：只更新 instance.last_heartbeat。

        为什么不复用 save_state：状态快照每 60 个 tick 才写一次，
        而「这个实例还活着」需要更快的信号，否则页面上 3 分钟不动
        就无法区分「没成交」和「进程死了」。
        """
        if not self.instance_id:
            return
        p = self.prefix
        sql = f"UPDATE `{p}instance` SET `last_heartbeat`=%s, `status`='running' WHERE `id`=%s"
        params = (_dt_now(), self.instance_id)

        def work():
            with self._lock:
                with self._connect_cursor() as cur:
                    cur.execute(sql, params)

        self._run(work, what="heartbeat")


# =============================================================================
# 只读端（控制台用）
# =============================================================================


class MySQLReader:
    """控制台用的只读查询。每次查询开临时连接，用完就关。

    控制台每 2 秒轮询一次，用长连接反而要处理「连接被 MySQL 掐断」；
    一次查询 ~1ms，开连接的开销可以忽略。
    """

    def __init__(self, dsn: str, prefix: str = DEFAULT_PREFIX):
        self.dsn = (dsn or "").strip()
        self.prefix = prefix
        self.enabled = bool(self.dsn) and pymysql is not None
        self.error = ""
        if self.enabled:
            try:
                parse_dsn(self.dsn)
            except ValueError as exc:
                self.enabled = False
                self.error = str(exc)

    def _cursor(self):
        cfg = parse_dsn(self.dsn)
        conn = pymysql.connect(**cfg, charset="utf8mb4", autocommit=True,
                               connect_timeout=CONNECT_TIMEOUT,
                               read_timeout=READ_TIMEOUT, cursorclass=DictCursor)
        return conn

    def _query(self, sql: str, params: Iterable = ()) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        conn = None
        try:
            conn = self._cursor()
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall() or []
            self.error = ""
            return list(rows)
        except Exception as exc:
            self.error = str(exc)[:200]
            return []
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass

    def summary(self, limit: int = 50) -> List[Dict[str, Any]]:
        """所有实例的看板汇总，最近心跳在前。"""
        p = self.prefix
        rows = self._query(
            "SELECT * FROM `v_instance_summary` "
            "ORDER BY (`status`='running') DESC, `last_heartbeat` DESC LIMIT %s",
            (int(limit),),
        )
        return mark_stale(rows)

    def one(self, instance_key: str) -> Optional[Dict[str, Any]]:
        p = self.prefix
        rows = self._query(
            "SELECT * FROM `v_instance_summary` WHERE `instance_key`=%s LIMIT 1",
            (instance_key,),
        )
        mark_stale(rows)
        return rows[0] if rows else None

    def positions(self, instance_id: int) -> List[Dict[str, Any]]:
        """某个实例当前持仓的档位明细（按档号升序）。

        控制台「网格档位」下拉选中一个实例后用它标出哪些档有仓；
        档位价格由调用方按实例的 base_price / grid_pct 复刻，
        这里只负责给「持仓事实」，不重复生成整条 ladder。
        """
        p = self.prefix
        return self._query(
            f"SELECT `level_idx`,`qty`,`entry_price`,`notional`,`fee` "
            f"FROM `{p}position` WHERE `instance_id`=%s ORDER BY `level_idx`",
            (int(instance_id),),
        )

    def recent_trades(self, limit: int = 50, instance_id: Optional[int] = None,
                      symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        p = self.prefix
        where, params = [], []
        if instance_id:
            where.append("`instance_id`=%s")
            params.append(int(instance_id))
        if symbol:
            where.append("`symbol`=%s")
            params.append(symbol)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        params.append(int(limit))
        return self._query(
            f"SELECT `id`,`instance_id`,`trade_ts`,`ts_epoch`,`action`,`direction`,"
            f"`level_idx`,`price`,`qty`,`notional`,`fee`,`pnl`,`entry_price`,`reason`,"
            f"`symbol`,`market` FROM `{p}trade` {clause} ORDER BY `id` DESC LIMIT %s",
            params,
        )

    def equity(self, instance_id: int, limit: int = 400) -> List[Dict[str, Any]]:
        p = self.prefix
        return self._query(
            f"SELECT `snap_ts`,`ts_epoch`,`price`,`net_pnl`,`realized_pnl`,"
            f"`unrealized_pnl`,`open_levels` FROM `{p}equity` "
            "WHERE `instance_id`=%s ORDER BY `id` DESC LIMIT %s",
            (int(instance_id), int(limit)),
        )

    def events(self, limit: int = 40) -> List[Dict[str, Any]]:
        p = self.prefix
        return self._query(
            f"SELECT `id`,`instance_id`,`evt_ts`,`level`,`kind`,`message` "
            f"FROM `{p}event` ORDER BY `id` DESC LIMIT %s",
            (int(limit),),
        )

    def aggregate(self) -> Dict[str, Any]:
        """跨实例汇总：总已实现、总浮盈、成交笔数、活跃数。

        单条 SQL 聚合，避免把几万行拉到 Python 里再 sum。
        """
        p = self.prefix
        # running 只数「心跳还新鲜」的：硬杀留下的僵尸行不该算成活跃实例，
        # 否则页面会显示「10 路在跑」而实际一个都没在交易。
        cutoff = (datetime.now() - timedelta(seconds=HEARTBEAT_STALE_SEC))
        rows = self._query(
            f"SELECT COUNT(*) AS instances, "
            "SUM(`status`='running' AND `last_heartbeat` >= %s) AS running, "
            "COALESCE(SUM(`realized_pnl`),0) AS realized, "
            "COALESCE(SUM(`unrealized_pnl`),0) AS unrealized, "
            "COALESCE(SUM(`net_pnl`),0) AS net_pnl, "
            "COALESCE(SUM(`open_levels`),0) AS open_levels, "
            "COALESCE(SUM(`close_cnt`),0) AS closes, "
            "COALESCE(SUM(`fees`),0) AS fees "
            "FROM `v_instance_summary`",
            (cutoff.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],),
        )
        return rows[0] if rows else {}


# 心跳超时阈值（秒）。超过这么久没有心跳的「running」行，实际已经是孤儿进程：
# 管理器被硬杀 / 断线 / 容器重启时，子进程没机会把 status 改回 stopped，
# 数据库里就会永远留着一条「运行中」。页面显示「运行中」但账户其实没在交易，
# 这种假状态比看到「已停止」更危险，所以读取端要按心跳重新判定。
HEARTBEAT_STALE_SEC = 180

# =============================================================================
# 小工具
# =============================================================================


def mark_stale(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把「心跳早就停了但 status 还是 running」的行改判成 stale。

    status 是写库那一刻的快照，进程被硬杀时没人会去改它，所以库里
    「运行中」并不等于「真的在跑」。判断依据只能是心跳时间：
    超过 HEARTBEAT_STALE_SEC 没有心跳，这个实例一定已经不在交易了。

    只改展示用的 status，原始值留在 status_db 里——
    排查时还要能区分「它自己没退干净」和「它正常停了」。
    """
    cutoff = datetime.now() - timedelta(seconds=HEARTBEAT_STALE_SEC)
    for row in rows:
        if str(row.get("status") or "") != "running":
            continue
        hb = row.get("last_heartbeat")
        # last_heartbeat 是 NULL 或不是 datetime（视图里有时是字符串）时，
        # 一律按「没心跳」处理：宁可说它超时，也不要谎报「运行中」。
        if isinstance(hb, datetime) and hb >= cutoff:
            row["stale"] = False
            continue
        row["status_db"] = "running"
        row["status"] = "stale"
        row["stale"] = True
    return rows


def _dt_now() -> str:
    """本地时间字符串，精确到毫秒。MySQL DATETIME(3) 直接吃这个格式。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _dt_from_epoch(epoch: Any) -> str:
    try:
        return datetime.fromtimestamp(float(epoch)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    except (TypeError, ValueError, OSError):
        return _dt_now()
