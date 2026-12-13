-- =============================================================================
-- schema.sql — 多币种网格 MySQL 表结构
-- =============================================================================
--
-- 设计目标（按重要性排序）：
--
--   1. 一个进程 = 一行 sg_instance
--      同一台机器可以同时跑 SOL/BTC/ETH/HYPE/BNB 的合约与现货网格，
--      每一路都有自己的参数、状态、成交与净值曲线，互不覆盖。
--
--   2. 看板的三类查询都要走索引，不允许全表扫
--      a) 某实例最近 N 笔成交  -> (instance_id, trade_ts)
--      b) 某币种某市场的历史   -> (symbol, market, trade_ts)
--      c) 全站最近成交 / 活跃实例 -> (trade_ts) / (status, last_heartbeat)
--      这三类正好对应 idx_inst_ts / idx_symbol_ts / idx_ts 三个索引。
--
--   3. 写入必须幂等
--      重启、补账、重复投递都不能把同一笔成交记两遍。
--      sg_trade 上有 uk_dedupe(instance_id, ts_epoch, action, level_idx)，
--      配合 INSERT IGNORE 天然去重。
--
--   4. 表只增不删
--      成交与净值是审计数据，只保留不更新；状态类表（sg_state / sg_position）
--      才是「当前快照」，用 upsert 覆盖。
--
-- 字符集统一 utf8mb4：币种名、停机原因里会出现中文，utf8 三字节存不下 emoji。
-- 引擎统一 InnoDB：需要事务与外键级联。
--
-- 手动初始化：
--   mysql -uroot -p < schema.sql
-- 程序内初始化：
--   storage.py 会自动执行同一份 DDL（CREATE ... IF NOT EXISTS），
--   所以不需要先手工建表；这份文件同时充当「表结构文档」。
-- =============================================================================

CREATE DATABASE IF NOT EXISTS `solgrid`
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_general_ci;

USE `solgrid`;

-- -----------------------------------------------------------------------------
-- 0. 元信息：记录 schema 版本，方便以后加字段时做迁移判断
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `sg_meta` (
  `k`          VARCHAR(64)  NOT NULL,
  `v`          VARCHAR(255) NOT NULL,
  `updated_at` DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                            ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (`k`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='schema 版本等元信息';

INSERT INTO `sg_meta` (`k`, `v`) VALUES ('schema_version', '1')
  ON DUPLICATE KEY UPDATE `v` = VALUES(`v`);

-- -----------------------------------------------------------------------------
-- 1. 实例表：一个网格实例一行
-- -----------------------------------------------------------------------------
--
-- instance_key 是业务主键，形如：
--     SOL/USDT:USDT|long|main|dry     合约·主网·模拟盘·做多
--     SOL/USDT|long|main|dry          现货·主网·模拟盘·做多
-- 它把「标的 / 市场 / 方向 / 环境」四个维度压成一个字符串，
-- 保证同一个配置重启后还是同一行（历史连续），不同配置绝不会撞行。
--
-- 为什么把 base_asset 单独冗余一列：
--     symbol 是 "SOL/USDT:USDT" 这种带分隔符的串，按币种汇总时
--     每次 SUBSTRING_INDEX 都算一遍，用不上索引。冗余一列 base_asset
--     之后，"按币种看所有实例" 可以直接走 idx_asset。
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `sg_instance` (
  `id`             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `instance_key`   VARCHAR(96)     NOT NULL COMMENT '业务主键 symbol|direction|env|live',
  `symbol`         VARCHAR(40)     NOT NULL COMMENT 'ccxt 符号，如 SOL/USDT:USDT',
  `base_asset`     VARCHAR(16)     NOT NULL COMMENT '基础币种，如 SOL / HYPE',
  `market`         ENUM('spot','swap') NOT NULL COMMENT '现货 / U 本位永续',
  `direction`      ENUM('long','short') NOT NULL,
  `exchange`       VARCHAR(24)     NOT NULL DEFAULT 'binance',
  `env`            ENUM('sandbox','main') NOT NULL DEFAULT 'main',
  `dry_run`        TINYINT(1)      NOT NULL DEFAULT 1 COMMENT '1=模拟盘（不真实下单）',
  `mode_label`     VARCHAR(24)     NOT NULL DEFAULT '' COMMENT '中文模式标签，如 主网-模拟盘',
  `status`         ENUM('starting','running','stopped','error') NOT NULL DEFAULT 'starting',
  `pid`            INT UNSIGNED    NULL,
  `base_price`     DECIMAL(24,8)   NOT NULL DEFAULT 0,
  `grid_pct`       DECIMAL(10,6)   NOT NULL DEFAULT 0,
  `order_notional` DECIMAL(18,4)   NOT NULL DEFAULT 0,
  `max_levels`     SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  `leverage`       TINYINT UNSIGNED  NOT NULL DEFAULT 1,
  `tp_mode`        VARCHAR(12)     NOT NULL DEFAULT 'avg',
  `tp_ladder`      VARCHAR(128)    NOT NULL DEFAULT '',
  `config_json`    JSON            NULL COMMENT '完整启动参数，便于复盘时还原',
  `started_at`     DATETIME(3)     NOT NULL,
  `stopped_at`     DATETIME(3)     NULL,
  `last_heartbeat` DATETIME(3)     NOT NULL,
  `created_at`     DATETIME(3)     NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  `updated_at`     DATETIME(3)     NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                                   ON UPDATE CURRENT_TIMESTAMP(3),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_instance_key` (`instance_key`),
  -- 看板「哪些实例还活着」：status 等值 + last_heartbeat 范围
  KEY `idx_status_hb` (`status`, `last_heartbeat`),
  -- 「这个币的合约和现货各跑得怎么样」
  KEY `idx_symbol_market` (`symbol`, `market`, `direction`),
  KEY `idx_asset` (`base_asset`, `market`),
  KEY `idx_started` (`started_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='网格实例注册表（一行一个进程）';

-- -----------------------------------------------------------------------------
-- 2. 当前状态快照：一个实例一行，覆盖写
-- -----------------------------------------------------------------------------
--
-- 为什么不把状态塞进 sg_instance：
--     心跳每 30 秒更新一次，而参数基本不变；混在一张表里会让
--     「改参数」和「刷心跳」争同一行的行锁，还会让实例表的
--     二级索引频繁变动。拆开之后两张表各按自己的频率写。
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `sg_state` (
  `instance_id`    BIGINT UNSIGNED NOT NULL,
  `price`          DECIMAL(24,8)   NOT NULL DEFAULT 0 COMMENT '最后一次行情价',
  `open_levels`    SMALLINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '当前持仓档数',
  `peak_levels`    SMALLINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '历史最大同时持仓',
  `open_count`     INT UNSIGNED    NOT NULL DEFAULT 0 COMMENT '累计开仓次数',
  `close_count`    INT UNSIGNED    NOT NULL DEFAULT 0 COMMENT '累计平仓次数',
  `realized_pnl`   DECIMAL(20,8)   NOT NULL DEFAULT 0 COMMENT '已实现净盈亏（扣双边手续费）',
  `unrealized_pnl` DECIMAL(20,8)   NOT NULL DEFAULT 0 COMMENT '浮动盈亏',
  `net_pnl`        DECIMAL(20,8)   NOT NULL DEFAULT 0 COMMENT '合计 = 已实现 + 浮动',
  `fees`           DECIMAL(20,8)   NOT NULL DEFAULT 0,
  `position_cost`  DECIMAL(20,8)   NOT NULL DEFAULT 0 COMMENT '持仓成本（名义金额合计）',
  `tp_closes`      INT UNSIGNED    NOT NULL DEFAULT 0 COMMENT '分段止盈平掉的档数',
  `drawdown_pct`   DECIMAL(10,4)   NOT NULL DEFAULT 0 COMMENT '相对峰值净值的回撤%',
  `tick`           BIGINT UNSIGNED NOT NULL DEFAULT 0,
  `stopped`        TINYINT(1)      NOT NULL DEFAULT 0,
  `stop_reason`    VARCHAR(128)    NOT NULL DEFAULT '',
  `updated_at`     DATETIME(3)     NOT NULL,
  PRIMARY KEY (`instance_id`),
  -- 反查「谁刚刚更新过」，用于判断数据新鲜度
  KEY `idx_updated` (`updated_at`),
  CONSTRAINT `fk_state_instance` FOREIGN KEY (`instance_id`)
    REFERENCES `sg_instance` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='实例当前状态（覆盖写）';

-- -----------------------------------------------------------------------------
-- 3. 当前持仓：一个实例 × 一个档位一行
-- -----------------------------------------------------------------------------
--
-- 主键 (instance_id, level_idx) 直接决定了「按实例查持仓」走聚簇索引，
-- 不需要额外索引。entry_price 上的二级索引用于「找出亏损最深的档」这类排查。
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `sg_position` (
  `instance_id`  BIGINT UNSIGNED   NOT NULL,
  `level_idx`    SMALLINT UNSIGNED NOT NULL COMMENT '第几档（0 起）',
  `qty`          DECIMAL(28,10)    NOT NULL DEFAULT 0,
  `entry_price`  DECIMAL(24,8)     NOT NULL DEFAULT 0,
  `notional`     DECIMAL(20,8)     NOT NULL DEFAULT 0 COMMENT '开仓名义金额 USDT',
  `fee`          DECIMAL(20,8)     NOT NULL DEFAULT 0,
  `opened_tick`  BIGINT UNSIGNED   NOT NULL DEFAULT 0,
  `opened_at`    DATETIME(3)       NULL,
  `updated_at`   DATETIME(3)       NOT NULL,
  PRIMARY KEY (`instance_id`, `level_idx`),
  KEY `idx_entry` (`instance_id`, `entry_price`),
  CONSTRAINT `fk_pos_instance` FOREIGN KEY (`instance_id`)
    REFERENCES `sg_instance` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='实例当前持仓（按档位）';

-- -----------------------------------------------------------------------------
-- 4. 成交明细：只追加，不更新
-- -----------------------------------------------------------------------------
--
-- 冗余 symbol / market 两列，是为了让「跨实例按币种查成交」不用 JOIN：
-- JOIN 在数据量大时会把「最近 50 笔 BTC 成交」变成一次昂贵的回表，
-- 而这张表是全库增长最快的表，必须让它能独立回答常见问题。
--
-- 唯一键 uk_dedupe 的三个维度足够区分同一 tick 内的多笔成交
-- （同一 tick 可能平掉多个档，level_idx 不同），又能挡住重放。
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `sg_trade` (
  `id`           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `instance_id`  BIGINT UNSIGNED NOT NULL,
  `trade_ts`     DATETIME(3)     NOT NULL COMMENT '本地时间（给人看）',
  `ts_epoch`     DECIMAL(16,3)   NOT NULL COMMENT 'Unix 秒（给程序排序，毫秒精度）',
  `action`       ENUM('open','close') NOT NULL,
  `direction`    ENUM('long','short') NOT NULL,
  `level_idx`    SMALLINT UNSIGNED NOT NULL,
  `price`        DECIMAL(24,8)   NOT NULL,
  `qty`          DECIMAL(28,10)  NOT NULL,
  `notional`     DECIMAL(20,8)   NOT NULL DEFAULT 0,
  `fee`          DECIMAL(20,8)   NOT NULL DEFAULT 0,
  `pnl`          DECIMAL(20,8)   NOT NULL DEFAULT 0 COMMENT '仅平仓有效，已扣双边费',
  `entry_price`  DECIMAL(24,8)   NULL,
  `reason`       VARCHAR(64)     NOT NULL DEFAULT '',
  `symbol`       VARCHAR(40)     NOT NULL,
  `market`       ENUM('spot','swap') NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_dedupe` (`instance_id`, `ts_epoch`, `action`, `level_idx`),
  -- a) 单实例时间线（看板成交列表）
  KEY `idx_inst_ts` (`instance_id`, `trade_ts`),
  -- 平仓统计：某实例所有平仓、按时间倒序
  KEY `idx_inst_action_ts` (`instance_id`, `action`, `trade_ts`),
  -- b) 跨实例按币种/市场看历史
  KEY `idx_symbol_ts` (`symbol`, `market`, `trade_ts`),
  -- c) 全站最新成交
  KEY `idx_ts` (`trade_ts`),
  CONSTRAINT `fk_trade_instance` FOREIGN KEY (`instance_id`)
    REFERENCES `sg_instance` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='成交明细（只追加）';

-- -----------------------------------------------------------------------------
-- 5. 净值/持仓曲线：周期性快照
-- -----------------------------------------------------------------------------
--
-- 这是全库第二大的表（10 个实例 × 每 3 分钟一条 ≈ 4800 条/天）。
-- 查询几乎永远是「某实例某时间段」，所以主索引是 (instance_id, snap_ts)，
-- 范围扫描后直接按时间排序，不需要额外排序步骤。
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `sg_equity` (
  `id`           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `instance_id`  BIGINT UNSIGNED NOT NULL,
  `snap_ts`      DATETIME(3)     NOT NULL,
  `ts_epoch`     DECIMAL(16,3)   NOT NULL,
  `price`        DECIMAL(24,8)   NOT NULL DEFAULT 0,
  `realized_pnl` DECIMAL(20,8)   NOT NULL DEFAULT 0,
  `unrealized_pnl` DECIMAL(20,8) NOT NULL DEFAULT 0,
  `net_pnl`      DECIMAL(20,8)   NOT NULL DEFAULT 0,
  `open_levels`  SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  `drawdown_pct` DECIMAL(10,4)   NOT NULL DEFAULT 0,
  PRIMARY KEY (`id`),
  KEY `idx_inst_ts` (`instance_id`, `snap_ts`),
  KEY `idx_ts` (`snap_ts`),
  CONSTRAINT `fk_equity_instance` FOREIGN KEY (`instance_id`)
    REFERENCES `sg_instance` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='净值曲线快照';

-- -----------------------------------------------------------------------------
-- 6. 事件：启动/停止/止损/止盈/一键平仓/重启/数据库异常
-- -----------------------------------------------------------------------------
--
-- 成交表回答「做了什么」，事件表回答「为什么」。
-- 复盘时最有价值的一条通常是「14:03 触发价格止损」，它不会出现在成交里。
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `sg_event` (
  `id`          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `instance_id` BIGINT UNSIGNED NULL COMMENT 'NULL = 管理器级事件',
  `evt_ts`      DATETIME(3)     NOT NULL,
  `level`       ENUM('info','warn','error') NOT NULL DEFAULT 'info',
  `kind`        VARCHAR(32)     NOT NULL COMMENT 'start/stop/restart/stop_loss/tp_ladder/flatten/db_error',
  `message`     VARCHAR(512)    NOT NULL DEFAULT '',
  PRIMARY KEY (`id`),
  KEY `idx_inst_ts` (`instance_id`, `evt_ts`),
  KEY `idx_kind_ts` (`kind`, `evt_ts`),
  KEY `idx_ts` (`evt_ts`),
  CONSTRAINT `fk_event_instance` FOREIGN KEY (`instance_id`)
    REFERENCES `sg_instance` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='运行事件（按时间追加）';

-- -----------------------------------------------------------------------------
-- 7. 汇总视图：控制台一次查询即可拿到所有实例的看板数据
-- -----------------------------------------------------------------------------
--
-- 用 LEFT JOIN 聚合子表，而不是在 SELECT 里写相关子查询：
-- 子查询会对每一行实例各扫一次成交表（N+1 问题），实例一多页面就卡。
-- 聚合子表虽然也要扫，但只扫「活跃实例」这部分（先由派生表过滤）。
-- SECURITY INVOKER：视图不提升权限，仍然按查询者自己的权限执行。
-- -----------------------------------------------------------------------------
CREATE OR REPLACE SQL SECURITY INVOKER VIEW `v_instance_summary` AS
SELECT
  i.`id`,
  i.`instance_key`,
  i.`symbol`,
  i.`base_asset`,
  i.`market`,
  i.`direction`,
  i.`exchange`,
  i.`env`,
  i.`dry_run`,
  i.`mode_label`,
  i.`status`,
  i.`pid`,
  i.`base_price`,
  i.`grid_pct`,
  i.`order_notional`,
  i.`max_levels`,
  i.`leverage`,
  i.`tp_mode`,
  i.`tp_ladder`,
  i.`started_at`,
  i.`last_heartbeat`,
  s.`price`,
  s.`open_levels`,
  s.`open_count`,
  s.`close_count`,
  s.`realized_pnl`,
  s.`unrealized_pnl`,
  s.`net_pnl`,
  s.`fees`,
  s.`position_cost`,
  s.`tp_closes`,
  s.`drawdown_pct`,
  s.`stopped`,
  s.`stop_reason`,
  COALESCE(t.`close_cnt`, 0)  AS `close_cnt`,
  COALESCE(t.`wins`, 0)       AS `wins`,
  COALESCE(t.`losses`, 0)     AS `losses`
FROM `sg_instance` i
LEFT JOIN `sg_state` s ON s.`instance_id` = i.`id`
LEFT JOIN (
  SELECT
    `instance_id`,
    SUM(`action` = 'close')                    AS `close_cnt`,
    SUM(`action` = 'close' AND `pnl` > 0)      AS `wins`,
    SUM(`action` = 'close' AND `pnl` <= 0)     AS `losses`
  FROM `sg_trade`
  GROUP BY `instance_id`
) t ON t.`instance_id` = i.`id`;
