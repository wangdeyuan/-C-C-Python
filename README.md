# -C-C-Python

# SOL 网格交易策略（单向做多 / 单向做空 / 双向）

基于 `ccxt` 的 SOL/USDT 网格策略，三个可独立运行的机器人 + 一个回测器 + 一个数据下载器 + 一套 Ubuntu 部署脚本。

> 风险提示：本项目仅用于学习策略原理、验证盈亏结构、做参数敏感性测试，不构成投资建议。
> 网格在震荡市里像印钞机，在单边趋势里像绞肉机，同一份代码两种命运。

## 文件清单

| 文件 | 行数 | 内容 |
|---|---|---|
| `common.py` | 1160 | 参数配置（含校验）、等比档位、ccxt 封装、状态原子落盘、**日志系统** |
| `grid_single.py` | 1523 | **单向网格**，`--direction long/short` 切换做多 / 做空 |
| `grid_dual.py` | 503 | **双向网格**，多空两条线并行（必须永续合约） |
| `storage.py` | 794 | **MySQL 落库**：建表、幂等写入、断库熔断（未配 DSN 自动关闭） |
| `schema.sql` | 313 | **表结构**：实例/状态/持仓/成交/净值/事件 6 表 + 汇总视图 + 索引 |
| `multi_grid.py` | 541 | **多实例管理器**：5 币种 × 合约/现货，崩溃重启、优雅停止 |
| `report_from_db.py` | 637 | **实跑报告**：从 MySQL 拉成交/净值，渲染成自包含 HTML（含对账） |
| `monitor.py` | 348 | **开仓闸门**（带滞回）+ 只读监控线程 |
| `backtest.py` | 839 | **回测器**：CSV / 合成行情、多空对比、参数扫描、导出明细 |
| `fetch_data.py` | 603 | **数据下载**：多交易所轮询、分页翻取、去重、缺口检测 |
| `dashboard.py` | 1791 | **网页控制台**：启停机器人、看持仓/成交/盈亏/日志（标准库实现） |
| `webui/` | — | 控制台前端（原生 HTML/CSS/JS，无框架、无 CDN） |
| `check_binance.py` | 324 | **连接体检**：网络 / 时钟 / 合约规格 / 余额 / 持仓模式（只读，不下单） |
| `BINANCE.md` | — | **接币安全流程**：测试网 → 测试网实盘 → 主网，含报错对照表 |
| `run_demo.py` | 212 | 三行情回放，对比单向 vs 双向（不需要 API KEY） |
| `run_monitor_demo.py` | 249 | 四行情验证「加不加闸门」，多空各跑一遍 |
| `QUICKSTART.md` | — | **到服务器上先跑这 6 条**（比 README 短，建议先看这个） |
| `deploy/install.sh` | — | Ubuntu 一键安装（venv + 目录 + 冒烟测试） |
| `deploy/sol-grid@.service` | — | systemd 模板单元（`%i` = long / short） |
| `deploy/backtest.sh` | — | 一键跑完「5 种行情 × 多空」回测矩阵 |
| `deploy/grid.env.example` | — | API 密钥环境变量模板（权限 600） |
| `deploy/sol-dash.service` | — | 控制台的 systemd 单元（只听 127.0.0.1） |
| `deploy/dash.env.example` | — | 控制台密码模板（权限 600） |
| `docs/dashboard-preview.png` | — | 控制台界面截图 |
| `data/sol_1m.csv` | — | **真实数据** 9900 根 1m，6.9 天，震荡 |
| `data/sol_15m.csv` | — | **真实数据** 9900 根 15m，103 天，-43.75% |
| `data/sol_1h.csv` | — | **真实数据** 9900 根 1h，413 天，-70.28% |
| `data/sample_sol_1m.csv` | — | 合成的 1440 根，震荡→下跌→V 型，只用于验证解析 |

**代码注释密度**：全仓 6401 行 / 注释 2432 行 = **38.0%**，
十个文件逐个都在 30% 以上（最低 30.1%，最高 52.9%）。
统计口径是 `tokenize` 取出 `COMMENT` 和 docstring 的实际行数，不含空行、不含纯括号行——
不是靠空行和括号撑出来的比例。注释写的是「为什么这么写」，不是「这行在做什么」。

---

## 一、快速开始（本地，3 分钟）

```bash
pip install -r requirements.txt      # 只有 ccxt

# 1) 先看回测，不联网、不需要密钥
python backtest.py --scenario oscillate --direction both

# 2) 用样例数据跑一遍完整矩阵
bash deploy/backtest.sh data/sample_sol_1m.csv

# 3) 模拟盘：拉真实行情、不真实下单、状态落盘
python grid_single.py --direction long
python grid_single.py --direction short

# 4) 完全离线跑通流程（验证部署用，价格是本地随机游走）
python grid_single.py --direction long --offline
```

所有参数都能命令行覆盖，`--help` 看全量：

```bash
python grid_single.py --help
python backtest.py --help
```

实盘必须 `--live` **并且**把密钥放环境变量，代码里没有任何硬编码密钥：

```bash
export BINANCE_KEY=xxx BINANCE_SECRET=yyy
python grid_single.py --direction long --live --base-price 0
```

`--base-price 0` = 自动取启动时最新价，**别照抄示例里的 150**（那是早期行情）。

接币安的完整流程（测试网 → 测试网实盘 → 主网）见 **[BINANCE.md](BINANCE.md)**，先跑体检：

```bash
python check_binance.py --sandbox       # 网络/时钟/合约规格/余额，只读不下单
python grid_single.py --sandbox --base-price 0                      # 测试网模拟盘
python grid_single.py --sandbox --live --base-price 0 --max-levels 8  # 测试网实盘（假钱真撮合）
python grid_single.py --live --proxy http://127.0.0.1:7890 --base-price 0   # 主网（需代理）
```

> 交易所用 `--exchange` 切（`binance/okx/bybit/gate/kucoin`），代理用 `--proxy` 或
> `HTTPS_PROXY` 环境变量，测试网用 `--sandbox`。合约符号带结算币：`SOL/USDT:USDT`；
> 现货去掉冒号 `SOL/USDT`，代码会自动切账户类型。
> 国内实测：`testnet.binancefuture.com`（测试网）可直连，`fapi.binance.com`（主网）直连超时。
> **实盘模式下行情拉不到会直接跳过本轮，绝不用假价格下单**——这是有意设计的安全保护，不要绕过。

---

## 一·五、网页控制台（不想敲命令就用这个）

```bash
export DASH_PASSWORD='一个至少10位的密码'
python dashboard.py                 # 打开 http://127.0.0.1:8787
```

![控制台界面](docs/dashboard-preview.png)

页面上能做的事：

| 区域 | 内容 |
|---|---|
| 顶部 | 运行状态、模式（测试网/主网 · 模拟/实盘）、服务器时间 |
| 价格条 | SOL 最新价、较基准涨跌、网格区间、格宽/档数 |
| 指标卡 | 合计盈亏、已实现、浮动、手续费、持仓档数/上限、去化率（平/开） |
| 当前持仓 | 每档开仓价、数量、浮动盈亏 |
| 网格档位 | 全部档位价格，标出「持仓」「现价」，打开时自动滚到现价附近 |
| 成交记录 | 时间、动作、**开仓价、成交价**、数量、净利 |
| 运行控制 | 方向 / 模式 / 单格金额 / 最大档数 / 格宽 / 杠杆 / 轮询 / 止损 / 基准价 / 代理，一键启动或优雅停止 |
| 运行日志 | 子进程日志最后 40 行，启动失败时直接看到原因 |

**安全设计**（这个页面能启停真实交易，所以按「会被扫描器打」的标准做）：

| 措施 | 说明 |
|---|---|
| 无默认密码 | 不配 `DASH_PASSWORD` 直接拒绝启动；短于 10 位也拒绝 |
| Session | 登录后 32 字节随机 id 放 `HttpOnly; SameSite=Strict` Cookie，服务端内存保存，12 小时过期 |
| CSRF | 所有写操作要求 `X-CSRF-Token`，只认 `application/json` 请求体 |
| 限流 | 同一 IP 5 次失败锁 5 分钟，失败固定延迟 0.4 秒 |
| 默认只听 127.0.0.1 | 外网访问用 `ssh -N -L 8787:127.0.0.1:8787 user@host`，或 nginx+HTTPS |
| 响应头 | 严格 CSP（禁内联脚本）、`nosniff`、`no-referrer`、`frame-ancestors none` |
| 渲染 | 前端全部 `textContent`，日志里的任何字符都不会被当成 HTML 执行 |

服务器上托管（systemd）：

```bash
sudo cp deploy/sol-dash.service /etc/systemd/system/
sudo cp deploy/dash.env.example /home/winer/solgrid/dash.env && sudo nano /home/winer/solgrid/dash.env
sudo chmod 600 /home/winer/solgrid/dash.env
sudo systemctl daemon-reload && sudo systemctl enable --now sol-dash
```

> **控制台和 `sol-grid@.service` 不要同时跑**：两者连同一个账户下单，等于两个策略抢一个仓位。
> 用控制台之前先 `sudo systemctl stop sol-grid@long`。
> 另外控制台退出时会一并停掉它启动的机器人（避免「以为关了、其实还在下单」）。

## 一·六、多币种并发 + MySQL 落库

### 1) 一句话说明

同一台机器可以同时跑 **SOL / BTC / ETH / HYPE / BNB** 的**合约与现货**网格，
每个组合是一个独立子进程，成交、持仓、净值、事件全部写进 MySQL。

```bash
export SOLGRID_MYSQL_DSN='mysql://solgrid:密码@127.0.0.1:3306/solgrid'

# 5 币种 × 2 市场 = 10 路，模拟盘，跑 10 分钟自动停
python multi_grid.py run --symbols SOL,BTC,ETH,HYPE,BNB --markets swap,spot \
    --mode main-dry --exchange gate --seconds 600

python multi_grid.py status     # 每路的 pid / 状态 / 重启次数
python multi_grid.py stop       # 优雅停止全部
```

控制台里也有「多币种并发」面板：勾币种和市场、点启动即可，
不用记命令；面板里的明细表直接读 MySQL。

### 2) 为什么是「一个实例一个进程」

| 方案 | 问题 |
|---|---|
| 一个进程开 10 个线程 | 策略要注册 `SIGTERM/SIGUSR1`，`signal` 只能在主线程注册；一路卡在网络请求里就停不下来 |
| systemd 模板开 10 个 unit | 实例集合是页面上勾出来的，随时会变；10 个 unit 的日志和状态得挨个找 |
| **管理器 + N 个子进程** | 崩一路不影响其它九路；停止是一组确定信号；日志/状态集中在一个目录 |

管理器负责三件事：**拉起**（顺序启动，间隔 0.6s 避免突发限频）、
**巡检**（每 2 秒回收退出码，异常退出按 3s/10s/30s 退避重启，最多 3 次）、
**收尾**（停止时逐路发信号，25 秒没退就强杀，并把数据库里的状态改成 stopped）。

### 3) 表结构（详见 `schema.sql`）

| 表 | 粒度 | 写入方式 | 关键索引 |
|---|---|---|---|
| `sg_instance` | 一个实例一行 | 启动 upsert，每 10 tick 刷心跳 | `uk_instance_key`、`idx_status_hb`、`idx_symbol_market` |
| `sg_state` | 一个实例一行 | 覆盖写（当前快照） | 主键 `instance_id` |
| `sg_position` | 实例 × 档位 | 成交后整表替换（事务） | 主键 `(instance_id, level_idx)` |
| `sg_trade` | 一笔成交一行 | 只追加，`INSERT IGNORE` 幂等 | `uk_dedupe`、`idx_inst_ts`、`idx_symbol_ts`、`idx_ts` |
| `sg_equity` | 周期快照 | 只追加 | `idx_inst_ts`、`idx_ts` |
| `sg_event` | 一条事件 | 只追加 | `idx_inst_ts`、`idx_kind_ts` |
| `v_instance_summary` | 视图 | 聚合实例 + 状态 + 平仓胜负 | — |

`instance_key` 的格式是 `SOL/USDT:USDT|long|main|dry`（标的|方向|环境|模拟/实盘），
它是业务主键：**重启命中的是同一行**，历史成交不会被切成碎片；
而「同币种的现货和合约」因为 symbol 不同，天然是两行。

索引是按「看板实际会怎么查」建的，不是按字段随便加：

```sql
-- a) 某实例最近 50 笔成交  -> idx_inst_ts
SELECT * FROM sg_trade WHERE instance_id=? ORDER BY trade_ts DESC LIMIT 50;
-- b) 某币种某市场的历史    -> idx_symbol_ts
SELECT * FROM sg_trade WHERE symbol='BTC/USDT' AND market='spot'
  AND trade_ts >= NOW() - INTERVAL 1 DAY;
-- c) 哪些实例还活着        -> idx_status_hb
SELECT * FROM sg_instance WHERE status='running'
  AND last_heartbeat > NOW() - INTERVAL 1 MINUTE;
```

### 4) 数据库挂了会怎样

不会停止交易。`storage.py` 里每个写入都包了 try/except，连续失败 3 次后
熔断 60 秒（期间只丢日志、不重试），恢复后自动续写。
这是刻意的取舍：**记账是附加功能，下单才是主流程**。

代价要说清楚：熔断期间产生的成交不会补写 MySQL（本地 JSONL 账本仍然完整），
所以对账时以 `*.trades.jsonl` 为准，数据库是「方便查询的副本」。

### 5) 建库与账号

```sql
CREATE DATABASE solgrid DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
CREATE USER 'solgrid'@'%' IDENTIFIED BY '换成强密码';
GRANT ALL PRIVILEGES ON solgrid.* TO 'solgrid'@'%';
```

不用手工建表：程序启动时会执行 `schema.sql`（`CREATE ... IF NOT EXISTS`），
这份文件同时充当表结构文档，DBA 要审就直接看它。

DSN 的格式、三种模式（回测 / 模拟盘 / 实盘）各自的落库开关、以及
「配了 DSN 却不生效」的排查顺序，见「八、部署到 Ubuntu → 配置 MySQL 落库（DSN）」。

---

## 二、三种策略的规则

### 单向做多（`--direction long`）

- 价格**下穿**第 i 档 → 买入第 i 档
- 价格**上穿**第 i 档 → 卖出第 i−1 档

第 0 档（最低）能买，最高档不能买（上方没档位止盈）。

```
154.54 ┤                        ← 卖光，空仓
153.02 ┤        ↑ 卖            ← 卖掉下面那档
151.50 ┤        ↑ 卖
150.00 ┤   ── 基准 ──
148.50 ┤        ↓ 买            ← 买 148.50
145.54 ┤        ↓ 买            ← 满仓，不再买
```

### 单向做空（`--direction short`）

完全镜像，只需把「买/卖」换成「开空/平空」：

- 价格**上穿**第 i 档 → 卖出开空第 i 档
- 价格**下穿**第 i 档 → 买入平空第 i+1 档

第 0 档（最低）不能开空（下方没档位止盈），最高档可以开空。
止损方向反过来：`止损线 = 最高档 × (1 + stop_loss_pct)`。

| 维度 | 做多 long | 做空 short |
|---|---|---|
| 开仓触发 | 下穿 | 上穿 |
| 平仓触发 | 上穿第 i 档 → 平 i−1 | 下穿第 i 档 → 平 i+1 |
| 可开仓区间 | 第 0 ~ N−2 档 | 第 1 ~ N−1 档 |
| 平仓盈亏 | (卖价 − 买价) × 数量 | (开空价 − 平空价) × 数量 |
| 止损线 | 最低档 × (1 − 15%) | 最高档 × (1 + 15%) |
| 越界禁开 | 价格 < 最低档 | 价格 > 最高档 |
| 账户要求 | 现货或合约 | **必须合约** |

两边共用同一个 `SingleGridBot` 类，只有 `cfg.direction` 不同。
写成两个文件、复制两份逻辑是更差的做法：任何一处修 bug 都要记得改两遍，早晚会漏。

### 双向网格（`grid_dual.py`）

同一套档位跑两条互不干扰的流水线：

- 上穿第 i 档 → 平掉第 i−1 档多单 + 开第 i 档空单
- 下穿第 i 档 → 平掉第 i+1 档空单 + 开第 i 档多单

价格往上走时空头建仓、多头止盈；往下走时多头建仓、空头止盈。
**不管往哪边走，总有一边在兑现利润**——这是它唯一的优势，也是它全部风险的来源。

---

## 三、使用场景

| | 适用 |
|---|---|
| **单向做多** | 中期看涨且反复震荡；现货账户、不碰合约；大资金分批建仓摊低成本；箱体上下沿明确；想用持仓赚现金流 |
| **单向做空** | 中期看跌且反复震荡；合约账户；想给现货持仓做部分对冲；熊市里让资金继续工作 |
| **双向** | 高波动、无方向横盘；事件前后宽幅震荡；已持现货想增强收益；不判断方向只知道会震荡 |

一句话：

> **有方向判断 → 用单向，顺着方向做；只确定会震荡 → 用双向，但杠杆砍半。**

三者都不适合单边趋势行情，只是双向亏得比单向少一点。

---

## 四、弊端：必须提前知道会怎么亏

### 单向做多

1. **单边下跌 = 越买越套，这是致命伤**
   每跌一格买一份，仓位和浮亏同步放大。跌到第 10 档时你已经满仓，价格还在跌。
   加杠杆就是爆仓，不加就是深度套牢。`max_open_levels` 和 `stop_loss_pct` 专治这个，别关。
2. **单边上涨 = 卖光后彻底踏空**
   一路涨一路卖，最后空仓看着它翻倍。心理上比亏钱更难受（实测：0 笔成交）。
3. **箱体判断错了，整条策略失效**
   假设全建立在「价格会回到区间内」。跌到 80 再也不回来，网格就成了一堆永久套牢仓位。
4. **资金利用率极低**：60 档配置实际同时持仓常常只有 10~20 档，其余闲置。
5. **手续费吃利润**：单笔净 = (格宽 − 2 × 费率) × 单格金额，**格宽低于往返费率就是每格必赔**，
   与行情无关。合约 taker 0.05% 时打平线是 0.10%，现货 0.20% 时是 0.40%。
   代码现在会在启动时按交易所真实费率硬拦（见「九、参数怎么调」）。
6. **浮亏期间的心理压力会摧毁纪律**：-30% 浮亏时大多数人会手动平仓，那一刻策略就死了。

### 单向做空（额外风险）

1. **亏损没有上限**。做多最多亏到 0，做空理论上可以亏到无限。必须设止损，必须低杠杆。
2. **资金费率是持续支出**。牛市里空头年化费率可能几十 %，持有几天的空头网格这是纯成本。
3. **逼空行情（short squeeze）**：价格连续拉升时，逐档开空 = 逐档加仓逆势，几小时就能打穿保证金。
4. **现货无法对冲**：做空必须有合约账户，多了一层平台和保证金风险。

### 双向（在单向基础上额外增加）

1. **保证金占用翻倍**：同样 12 档，双向需要 2 倍保证金。
2. **单边趋势里逆势那条腿持续放血**：牛市空头不断开空被套，熊市多头不断接刀。
3. **「两边都赚」是错觉**：它只是把方向风险换成了敞口风险，净敞口决定真实盈亏。
4. **资金费率最容易被忽略**：代码里**没有**实现费率统计，实盘前自己去查 `funding rate`。
5. **强平逻辑更复杂**：全仓模式下一边浮亏会侵蚀另一边保证金。
6. **上下沿止损会砍掉盈利的一边**：突破上沿触发止损时，赚钱的多头会被一起平掉。

| 弊端 | 单向做多 | 单向做空 | 双向 |
|---|---|---|---|
| 单边下跌套牢 | 严重 | 无（顺风） | 中等 |
| 单边上涨亏损 | 踏空（不亏钱） | **严重且无上限** | 空头亏损 |
| 保证金占用 | 1x | 1x | 2x |
| 资金费率 | 现货无 / 合约多头有 | **有，牛市成本极高** | 有 |
| 实现复杂度 | 低 | 低（镜像） | 中高 |

---

## 五、回测：怎么验证「值不值得跑」

### 五种行情 × 两个方向

`python backtest.py` 内置五种合成行情。参数：格宽 0.15%、上下各 50 档、单格 20U、
上限 60 档、止损 15%、逐档止盈 0.3%，手续费按市场取（合约 0.05% / 现货 0.20%）。

| 行情形态 | 做多 | 做空 | 说明 |
|---|---|---|---|
| 震荡（±8%，6 个整周期） | **+8.73** | **+7.79** | 两个方向都赚，收益接近——网格赚的是震荡不是方向 |
| 单边上涨 +40% | +7.22 | **−166.62** | 做多早早卖光只赚 7U；做空逐档逆势开空，巨亏 |
| 单边下跌 −30% | **−122.42** | +7.36 | 完全镜像：做多套牢，做空顺势 |
| V 型反转（−20% 再涨回） | +2.98 | −89.80 | 做空在反弹段开的仓全部浮亏 |
| 随机游走 | +37.61 | +55.11 | 无趋势时两者都赚，成交次数最多 |

**核心结论：单向网格的盈亏几乎完全由「行情方向」决定，不是由参数决定。**
同一套参数，行情换个方向，+8 和 −166 是同一个策略跑出来的。

所以选方向比调参数重要得多。方向选错，再怎么调格宽都是亏。

### 用真实历史数据

包里已经带了三份从 Gate.io 下载并校验过的真实数据（UTC 时间，无缺口）：

| 文件 | 周期 | 覆盖 | 行情 |
|---|---|---|---|
| `data/sol_1m.csv` | 1m | 6.9 天 | 53.3 ~ 63.2，宽幅震荡（18 段折返） |
| `data/sol_15m.csv` | 15m | 103 天 | 102.73 → 57.79，**−43.75%** |
| `data/sol_1h.csv` | 1h | 413 天 | 194.50 → 57.80，**−70.28%** |

```bash
# 基础：收盘价模式（保守）
python backtest.py --csv data/sol_15m.csv --direction both

# 参考：每根 K 线展开 low→high（乐观，成交次数更多）
python backtest.py --csv data/sol_15m.csv --ohlc hl --direction both

# 参数扫描：格宽从 0.2% 到 0.8%
python backtest.py --csv data/sol_1m.csv --sweep-grid 0.002,0.003,0.004,0.006,0.008
```

真实数据跑出来（同一套参数：格宽 0.4%、上下 50 档、单格 20U、上限 60 档）：

| 数据 | 做多 | 做空 | 最大回撤 |
|---|---|---|---|
| 1m，6.9 天震荡 | +13.12 | +15.47 | 32 / 65 |
| 15m，103 天 −43.75% | **−330.89** | **+131.32** | 395 / 159 |
| 1h，413 天 −70.28% | **−122.32** | **+46.92** | 132 / 8 |

**真实数据把合成行情的结论放大了一个数量级**：合成行情里做多亏 −122，
真实 103 天行情里做多亏 −331，而同期做空赚 +131。差距不是因为数据不同，
是因为真实的下跌有足够的持续时间和折返次数，让逆势那条腿把 60 档全部买满并死扛到底。

真实数据里的做多胜率仍显示 91.3%——因为止损前每笔平仓都是小赚，
亏的全在「期末浮亏 −330」这一项里。**胜率和盈亏三件套必须一起看**，
这是网格最容易骗人的地方。

### 下载新的数据

`fetch_data.py` 支持 binance / okx / bybit / gate / kucoin / mexc 六家，自动翻页、去重、查缺口：

```bash
python fetch_data.py --check                                     # 先看哪家连得上
python fetch_data.py --exchange gate --days 7 --timeframe 1m     # 下最近 7 天 1m
python fetch_data.py --exchange gate --days 120 --timeframe 15m --out data/sol_15m.csv
python fetch_data.py --selftest                                  # 离线自检（不联网）
```

两个必须知道的限制：

1. **国内机房基本连不上 binance / okx / bybit**，实测六家里只有 gate 直连可用。
   不通就 `--proxy http://127.0.0.1:7890`，或者从交易所网页导出 CSV 手工放进 `data/`。
2. **交易所只保留最近约 10000 根**。1m 只有 6.9 天，想要更长的历史只能用更大的周期
   （15m ≈ 103 天，1h ≈ 413 天）。脚本会自动收窄范围并明确告诉你实际拿到了多少。

CSV 格式很宽松：自动探测分隔符（`, \t ; |`）、大小写不敏感的列名、
有 `close` 列就优先用、没有表头也能猜。也支持只有一列价格。

### 回测器做了什么、没做什么

**做了**：手续费（双边）、滑点=0、价格穿越判定、止损、闸门、逐笔成交明细导出、
最大回撤（按每 tick 净值算）、胜率、平均单笔利润、峰值敞口、行情形态识别。

**没做**：资金费率、盘口深度、下单失败重试、交易所最小下单量、
闪崩时流动性消失。所以**回测数字先打八折再看**。

**形态识别**用「趋势效率 = |净涨跌| / 振幅」而不是「折返段数」：
真实数据里折返段数永远偏多（103 天 15m 有 84 段折返），
用段数判断会把 −43.75% 的下跌标成「宽幅震荡」，然后结论里写「两个方向收益接近」，
而表里差了 460U。这类自相矛盾的结论比没有结论更糟，所以判定逻辑改过一次。

输出文件：`results/<时间戳>/metrics.csv`（汇总）、`trades_long.csv` / `trades_short.csv`（逐笔明细）。

---

## 六、开仓闸门：开得多、平得少就暂缓开仓

### 规则

```
open_count  = 累计开仓格数（只增不减；做多=买入，做空=卖出开空）
close_count = 累计平仓格数（只增不减）

去化率 close_ratio = close_count / open_count
在途库存 in_flight = open_count - close_count

暂停开仓：open_count >= 30  且  close_ratio < 66%
恢复开仓：close_ratio >= 75%
```

对你原始描述就是：**100 格网格里，开仓攒够 30 格，但只平掉不到 20 格（< 66%），就先别开了。**

注意命名：内部统一用「开仓/平仓」而不是「买入/卖出」。做多时开仓=买、平仓=卖；
做空时开仓=卖、平仓=买。如果按「买/卖笔数」统计，做空网格会彻底算错。

### 为什么必须同时看「量」和「率」

| 状态 | in_flight | close_ratio | 含义 |
|---|---|---|---|
| 开 8 / 平 0 | 8 | 0% | 刚开机，正常建仓，**不该拦** |
| 开 30 / 平 20 | 10 | 67% | 跑了很久，去化偏慢，**该盯** |
| 开 30 / 平 8 | 22 | 27% | 在下跌里不停接货，**必须拦** |

只看 `in_flight` 的话前两者几乎一样（8 vs 10），但含义完全不同。所以 `open_trigger=30` 不能省。

### 为什么必须有滞回带

只设一条线会抖动：ratio=66% 恢复 → 开一格变 64.5% → 暂停 → 平一格恢复 → 再开 → 再暂停。
所以暂停线 66%、恢复线 75%，中间 9 个百分点缓冲。实测 1601 步震荡行情里闸门只开合 **4 次**。

### 线程模型（最容易做错的地方）

**决策不能放在独立线程里。** 线程 A 判断「可以开」、线程 B 也判断「可以开」，两笔单都会下出去，
这是经典 TOCTOU 竞态。本实现的分工：

- `BuybackGate.evaluate()` 在**主循环里同步调用**，决定这一格开不开
- `MonitorThread` 只做**只读观察**：定时打印健康度、在「放行 ↔ 暂停」翻转时推告警
- 线程读的是主循环整体替换的一份快照，单次引用赋值是原子的，**零锁**
- 线程抛异常也不影响交易主循环（异常在 `_tick()` 里被吞掉）

### 实测：值不值

`python run_monitor_demo.py`（100 格 / 0.4% / 单格 20U / 上限 60 档）：

| 行情 | 闸门关 | 闸门开 | 差异 | 峰值敞口 |
|---|---|---|---|---|
| 做多·震荡 ±8%（20 周期） | +110.46 | +100.98 | **−9.47（−8.6%）** | 40 → 40 档 |
| 做多·单边跌 −17% | −79.71 | −69.70 | **+10.00** | 46 → 30 档 |
| 做多·极端跌 −23% | −152.69 | −112.10 | **+40.58（+26.6%）** | 50 → 30 档 |
| 做多·V 型反转 | +2.99 | +1.93 | **−1.06** | 46 → 30 档 |
| 做空·震荡 ±8% | +106.90 | +95.08 | **−11.81（−11.0%）** | 40 → 40 档 |

结论：

- **跌得越狠，闸门价值越大**（−23% 时少亏 26.6%，敞口从 1000U 压到 600U）
- **震荡市固定误伤 8~11% 的利润**，这是它的成本
- **做空在下跌行情里闸门几乎不介入**（去化率本来就高），要验证做空的闸门价值得看上涨行情

一句话：**用确定的小成本（震荡少赚 8%），换不确定的大保护（暴跌少亏 27%）。**

### 闸门参数

| 参数 | 保守 | 激进 | 说明 |
|---|---|---|---|
| `--gate-trigger` | 40 | 20 | 越小介入越早，误伤也越多 |
| `--gate-ratio` | 0.75 | 0.50 | 去化率低于此值暂停 |
| `--gate-resume` | 0.85 | ratio + 0.05 | 必须 > `gate-ratio`，否则抖动（构造时会报错） |

**`max_open_levels` 必须大于 `gate_trigger`**（比如闸门 30、硬上限 60），
否则闸门永远没机会先触发，整套 monitor 逻辑退化成普通硬上限，白写。
这条规则写在 `GridConfig.__post_init__` 里，配错了启动就报错。

`--no-gate` 一键关闭，用来做对照组。

---

## 七、日志：部署到服务器后靠它排查

### 两个出口

```
logs/single-long.log      ← 程序日志（业务事件，按大小滚动：10MB × 6 份）
logs/single-short.log
logs/dual.log
logs/stdout-long.log      ← systemd 捕获的进程级输出（traceback 在这里）
logs/stderr-long.log
```

用 `RotatingFileHandler` 而不是按天切：systemd 托管的进程没有 cron 帮你切，
日志涨到几 GB 会把磁盘写满，然后进程因为「写日志失败」崩掉。

### 每行都带 run_id

```
2026-12-12 16:32:31 | INFO  | 1212-163228 | [开仓] 买入开多 第49档 @ 149.3877 ...
                        ↑级别    ↑启动时刻      ↑事件标签
```

同一台机器跑多份配置时，靠 `run_id` 分清哪行是哪个进程打的。

### 事件标签（直接 grep 用）

| 标签 | 内容 | 什么时候看 |
|---|---|---|
| `[启动]` | 参数快照、档位表、起始价 | 确认配置没写错 |
| `[开仓]` / `[平仓]` | 档位、成交价、数量、手续费、净利、持有时长 | 对账 |
| `[状态]` | 每 N tick 一行：价格/持仓/浮盈/闸门摘要 | 看整体节奏 |
| `[心跳]` | 每 N tick 一行：运行时长、tick 数、回撤 | **判断进程是否还活着** |
| `[监控]` | 监控线程面板：放行/暂停、去化率 | 看闸门有没有乱动 |
| `[闸门]` | 闸门介入的原因 | 排查「为什么没开仓」 |
| `[风控]` | 止损、越界禁开、最大档数 | **必看** |
| `[行情]` | 拉价失败/恢复 | 网络问题 |
| `[汇总]` | 退出时的一次性总结 | 复盘唯一入口 |

常用命令：

```bash
tail -f logs/single-long.log                  # 实时盯
grep -E "\[开仓\]|\[平仓\]" logs/single-long.log   # 只看成交
grep -E "\[风控\]|\[闸门\]" logs/single-long.log   # 只看风控事件
grep "\[汇总\]" logs/single-long.log           # 上次运行的结果
grep ERROR logs/single-long.log                # 只看错误
```

### 关键设计

- **每笔成交立刻落盘状态**（原子替换写），崩溃不丢仓
- **每 N tick 主动落一次盘 + 打一行心跳**，成交量稀疏时也知道进程活着
- **告警去重**：同一档反复触发「已达上限」只打一次，否则一天几百兆全是同一句
- **行情失败降噪**：前 3 次每次打，之后每 20 次打一次
- **退出打印汇总**：已实现/浮动/手续费/胜率/盈亏比/峰值敞口/最大回撤

---

## 八、部署到 Ubuntu

### 一键安装

```bash
sudo bash deploy/install.sh                        # 默认 /home/winer/solgrid
sudo bash deploy/install.sh /home/winer/solgrid    # 显式指定（等价于默认）
bash deploy/install.sh ~/solgrid                   # 装到自己家目录（无需 sudo）
```

脚本做七件事：检查 Python ≥3.9 → 验证 venv/ensurepip 可用 → 确定运行用户 →
复制代码（排除 logs/results/state）→ **渲染 systemd 单元** → 建 venv 装依赖 →
**离线跑一遍回测做冒烟测试**。任何一步失败立刻停止，不会带着半成品继续。

**安装目录默认是 `/home/winer/solgrid`**：家目录不需要 sudo，日常改配置、看日志不用提权；
备份时打包一个目录就够。代价是家目录被误删就全没了，所以 `state/` 和 `grid.env` 要单独备份。

> **`/opt/solgrid` 已被脚本硬性拒绝**。老版本装过 `/opt/solgrid` 的机器要先把旧服务停掉删干净，
> 否则会出现「systemd 跑 /opt 的旧代码、你改家目录的新代码」这种查不出来的问题。

运行用户按路径自动决定，不用手动指定：

| 安装目录 | 运行用户 | 说明 |
|---|---|---|
| `/home/winer/solgrid` | `winer` | 从路径推断目录主人，不新建账号 |
| `/srv/solgrid` | `solgrid` | 新建 nologin 系统账号，最小权限（`/opt` 不允许） |
| `/home/<别人>/solgrid` | `<别人>` | 自动纠正，避免文件 chown 给 root 导致服务读不了 |

> 也可以把压缩包**直接解到 `/home/winer/solgrid`** 再执行 `deploy/install.sh`：
> 脚本检测到「源码目录 == 安装目录」会跳过复制步骤（就地安装），不会 rsync 到自己。

> 安全阀：`install.sh /home/winer` 会被自动改成 `/home/winer/solgrid`。
> 因为复制用的是 `rsync -a --delete`，直接装在家目录根下会**清空整个家目录**（含 `.ssh`）。
> `/`、`/home`、`/root`、`/etc` 这类过浅目录会被直接拒绝。

### 配置密钥

```bash
sudo cp /home/winer/solgrid/deploy/grid.env.example /home/winer/solgrid/grid.env
sudo nano /home/winer/solgrid/grid.env          # 填 BINANCE_KEY / BINANCE_SECRET
sudo chmod 600 /home/winer/solgrid/grid.env     # 只有属主能读
sudo chown winer:winer /home/winer/solgrid/grid.env
```

密钥只放环境变量：写进代码会跟着 git 泄露，写在命令行会留在 `history` 和 `ps aux` 里。

### 配置 MySQL 落库（DSN）

**DSN（Data Source Name）就是一行「怎么连 MySQL」的 URL**，不是数据库本身，
只描述连接地址 + 账号 + 库名。项目里固定环境变量名 `SOLGRID_MYSQL_DSN`
（`storage.py:56`），格式：

```text
mysql://solgrid:<密码>@127.0.0.1:3306/solgrid
 └──user ─┘ └────host──┘ └port┘ └db┘
```

`parse_dsn()`（`storage.py:75`）把它拆成 dict 直接喂给 `pymysql.connect(**cfg)`，
并固定 `charset=utf8mb4`、`autocommit=True`、`connect_timeout=3 / read_timeout=8`。

| 项 | 规则 |
|---|---|
| 协议 | 只认 `mysql://` / `mysql+pymysql://`；不含 `://` 时自动补 `mysql://` |
| 端口 | 省略默认 3306 |
| 库名 | **必须有**，缺了直接 `ValueError` |
| 不支持 | unix_socket、`?charset=` 之类查询参数（部署形态是同机 TCP） |
| 密码特殊字符 | 走 `unquote()`，`@ : / # ? %` 要 percent-encode，`p@ss:word` → `p%40ss%3Aword` |
| 日志安全 | `mask_dsn()` 只输出 `user@host:port/db`，密码绝不进日志 |

**它同时是落库总开关**：`MySQLStorage.enabled = bool(dsn)`（`storage.py:174`），
只读端 `MySQLReader.enabled = bool(dsn) and pymysql is not None`（`storage.py:673`）。
空 / 非法 / 缺 pymysql → 静默关闭落库，**交易照常跑**；非空且合法 → 自动执行
同目录 `schema.sql` 建表（`ensure_schema()`，`CREATE ... IF NOT EXISTS` 幂等）。
断库连续 3 次失败暂停写 60s，也不影响下单（见「一·六 · 4) 数据库挂了会怎样」）。

> 先按「一·六 · 5) 建库与账号」手工建好库和账号，**程序不会替你建库**：
> 库不存在时 `ensure_schema()` 会退化成带库连接报 `Unknown database`，
> 连续 3 次触发 60s 熔断。
> 无 sudo 的机器可以直接跑 `bash deploy/install_mysql.sh`（8 步幂等）：
> `apt download` 解包到 `~/mysql-local`，本机 `127.0.0.1:3306` 起 mysqld，
> 并顺带写 `dash.env`、重启控制台。

**三种模式的落库开关**

开关不由「模式」决定，而由「这个进程是不是 `grid_single`」+「有没有 DSN」决定：

| 模式 | 入口 | 读 DSN | 落库 | 数据去向 |
|---|---|---|---|---|
| 回测 `backtest` | `/api/backtest` → `run_backtest()` → `backtest.py` | 否 | **不写** | `data/K_bt_*.csv`、`results/K_bt_*/metrics.csv` + `trades_*.csv` |
| 模拟盘 `sandbox-dry` / `dry-run` | `/api/control start` → `grid_single.py` | 是 | **写** | 6 张 `sg_*` 表 + 并行本地 `state/*.jsonl` |
| 实盘 `live` | 同上 | 是 | **写** | 同上 |

`env` / `dry_run` 只是 `sg_instance` 里的两列标记（`sandbox` / `1`），不参与开关判断。
回测是纯离线计算，把几百笔虚拟成交塞进 `sg_trade` 会污染 `/api/multi` 聚合和
`v_instance_summary` 的实盘统计，所以刻意不写。

**判定链与开关方法**

1. `dash.env`（或命令行）→ `BotController.__init__`（`dashboard.py:593`），**进程启动时只读一次**。
2. 单实例 `start()`（`:877`）/ 多路 `start_multi()`（`:1192`）加 `--mysql-dsn`，
   `multi_grid.py:223` 再转发给每个子进程。
3. `grid_single.py:1460` 落到 `GridConfig.mysql_dsn`（CLI > `SOLGRID_MYSQL_DSN` > 空）；
   `mysql_enabled = not --no-mysql`。
4. `grid_single.py:166` → `MySQLStorage` → `ensure_schema()` → 写 6 张表。
5. 只读端 `App.multi()`（`:1813`）用**同一个 DSN** 建 `MySQLReader`，
   决定 `/api/multi` 的 `db.enabled` 和 `instances/aggregate/trades` 是否有值。

```bash
echo "SOLGRID_MYSQL_DSN=mysql://solgrid:<密码>@127.0.0.1:3306/solgrid" >> dash.env
chmod 600 dash.env

# 改完必须重启控制台：DSN 在进程启动时只读一次
tmux kill-session -t dash
tmux new-session -d -s dash -c /home/winer/solgrid \
  "set -a && . ./dash.env && set +a && exec .venv/bin/python dashboard.py >> logs/dash.log 2>&1"
```

关闭：删掉 DSN，或子进程级 `--no-mysql`（`grid_single.py:1559` / `multi_grid.py:564`）。
**不落库 ≠ 不记账**，本地 `state/*.json.trades.jsonl` 始终在写。

> `--mysql-dsn` 会明文出现在 `ps` 输出里，同机其他用户可见密码；
> 所以 DSN 走 `dash.env`(600)，不要写进 `ExecStart` 或 unit 文件。

**配了 DSN 却不生效**，按这个顺序查：① 没重启 `dash`（最常见）；
② DSN 格式非法 / 密码没转义 → 看 `/api/multi` 的 `db.error`；
③ 库或账号没先建；④ `.venv` 缺 `pymysql` / `cryptography`
（后者影响 MySQL 8 默认的 `caching_sha2_password`）；⑤ 正处于 60s 熔断窗口。
`aggregate` 全是 `None` 不是故障，就是 `db.enabled=false` 的预期表现。

**工作区文件前缀**（对应控制台左侧导航「测试网 / 主网 / K线回测」）

| 工作区 | 模式 | 前缀 | 涉及文件 |
|---|---|---|---|
| 测试网 | `sandbox-*` | `test_` | `state/test_dashboard_profile.json`、`test_dash_*.json` 及其 `.trades.jsonl` |
| 主网 | `main-*` | 无 | 沿用 `dashboard_profile.json`、`dash_*.json` |
| K 线回测 | `backtest` | `K_` | `state/K_dashboard_profile.json`、`data/K_bt_*.csv`、`results/K_bt_*/` |

前缀由 `workspace_prefix(mode)` 判定，不依赖前端导航点击状态；`_detect_profile_path()`
启动时取三份 profile 里最近修改的那份作为当前工作区。首次切到新前缀时会用当前参数
初始化一份，并把旧状态文件与账本**复制**过去（旧文件保留，不删除），所以升级不会丢账本。

### systemd 托管

> 仓库里的 `.service` 是**模板**，路径写成 `__APP_DIR__`、用户写成 `__APP_USER__`。
> `install.sh` 在安装时会把它们替换成实际值，渲染结果放在 `/home/winer/solgrid/deploy/`。
> **不要直接 cp 仓库里的原始文件**，否则 systemd 报
> `WorkingDirectory=__APP_DIR__ 不存在`——看着像路径写错，其实是占位符没渲染。

```bash
sudo cp /home/winer/solgrid/deploy/sol-grid@.service /etc/systemd/system/
sudo cp /home/winer/solgrid/deploy/sol-dash.service   /etc/systemd/system/  # 网页控制台
sudo systemctl daemon-reload

# 先跑模拟盘观察
sudo systemctl start sol-grid@long
sudo journalctl -u sol-grid@long -f

# 确认日志里价格在动、无异常后，加 --live 再重启
sudo systemctl restart sol-grid@long

# 确认可用再开机自启
sudo systemctl enable sol-grid@long
```

`@` 是模板实例名：`sol-grid@long` / `sol-grid@short` 共用一份单元文件，
`%i` 自动替换成 `long`/`short`，状态文件和日志文件因此自动分开。

常用命令：

```bash
systemctl status sol-grid@long          # 状态
sudo systemctl stop sol-grid@long       # 停止（发 SIGTERM，优雅退出）
sudo systemctl restart sol-grid@long    # 改完参数重启
journalctl -u sol-grid@long -n 200      # 最近 200 行进程输出
systemctl list-units 'sol-grid*'        # 看所有实例
```

### 为什么能优雅退出

程序接管了 `SIGINT` / `SIGTERM` / `SIGHUP`：收到信号后把 `_stop_requested` 置 True，
主循环跑完当前 tick 就退出，然后落盘状态、打印汇总、停掉监控线程。

systemd 的 `systemctl stop` 发的就是 SIGTERM，`TimeoutStopSec=30` 给了足够时间。
**如果把 `KillSignal` 改成 SIGKILL，那笔「已下单未记账」的成交就会丢，重启后账目对不上。**

### 长期运行的运维要点

```bash
# 1) stdout 日志不受程序管理，会一直涨，加一条 logrotate
sudo tee /etc/logrotate.d/sol-grid >/dev/null <<'EOF'
/home/winer/solgrid/logs/stdout_*.log /home/winer/solgrid/logs/stderr_*.log {
    weekly
    rotate 4
    compress
    missingok
    notifempty
    copytruncate
}
EOF

# 2) 每天看一眼回撤和持仓
grep "\[汇总\]" /home/winer/solgrid/logs/single-long.log | tail -1

# 3) 磁盘和内存
du -sh /home/winer/solgrid/logs; free -m
```

### 部署报错对照（装依赖阶段）

| 报错 | 原因 | 处理 |
|---|---|---|
| `ensurepip is not available` | 缺 `python3-venv`（`import venv` 能过，但建 venv 会失败） | `sudo apt install -y python3.10-venv`（版本号用 `python3 -V` 看） |
| `externally-managed-environment` | Ubuntu 23+ 禁止往系统 Python 装包 | 必须用 venv，不要加 `--break-system-packages` |
| `sudo: command not found` | 容器 / 精简镜像里没有 sudo 但已是 root | 脚本已兼容（自动透明转发） |
| `No module named ensurepip` 之后 pip 装不上 | 连 apt 都修不了 | 脚本会走 `--without-pip` + `get-pip.py` 兜底 |

> 遇到 `ensurepip` 报错后**重跑脚本前先删掉半成品**：`sudo rm -rf /home/winer/solgrid/.venv`。
> 目录残留会让脚本以为「已经建好了」，然后用一个没有 pip 的 venv 去装依赖，报错更难懂。
> 新版 `install.sh` 已能自动识别并清理这种残缺目录。

### 不要做的事

- **不要用 root 跑**：策略不需要任何特权，`User=solgrid` 能把风险关在一个空目录里
- **不要在同一个账户同时跑 long 和 short**：两者会互相抵消仓位，且都以为自己独占账户
- **不要 `systemctl enable` 之后再改参数**：`daemon-reload` 后才生效，否则你以为改了其实没改
- **不要对 `state/*.json` 手工编辑**：格式错了会按空仓启动，等于凭空丢掉所有持仓记录

日常部署、启停、检查命令（含手动重启 MySQL）汇总在文末「十二、常用命令速查」。

---

## 九、参数怎么调

| 参数 | 建议值 | 说明 |
|---|---|---|
| `--grid-pct` | 合约 0.0015 / 现货 0.006 | 必须 ≥ 2× 单边费率（否则拒绝启动），3× 是舒适区。见下方公式 |
| `--fee-rate` | 不填（自动） | 启动时问交易所要真实 taker；填了就关闭自动查询 |
| `--tp-mode` | `level` | 逐档止盈，每笔盈亏能单独算清；填了 `--tp-ladder` 则自动切 `avg` |
| `--tp-level-pct` | 0.003 | 单档 0.3%：扣掉 0.10% 往返手续费后每档净赚 0.2% |
| `--down` / `--up` | 8 ~ 15（粗）/ 40~60（细） | 太少接不住跌幅，太多大部分档位永远触发不了 |
| `--notional` | 总资金 / 档数 | 保证满仓时不超过你能承受的钱 |
| `--max-levels` | 总档数 × 60~70% | 留 30% 余量应对超预期行情 |
| `--leverage` | 2~3（单向）/ 1~2（双向） | 杠杆只影响爆仓距离，不影响收益率 |
| `--stop-loss` | 0.10 ~ 0.20 | 相对「最外档」的距离，实际亏损会更大（持仓均价高于最外档） |
| `--interval` | 2 ~ 5 秒 | 太频繁会触发交易所限频 |
| `--log-every` | 20（实盘）/ 1（回测） | 每 N 个 tick 打一行状态 |

参数不是调出来的，是试出来的：用真实历史 K 线跑 `--sweep-grid`，看
「成交次数 × 单格利润 − 手续费」是否为正，再决定上线。

### 格宽的算法（先算门槛，再谈策略）

```
单笔净收益 = (平仓幅度 − 2 × 单边费率) × 单格金额
```

「平仓幅度」要么是格宽（反弹一格平），要么是 `--tp-level-pct`（逐档止盈），
**两个都必须大于往返费率**。按交易所实际 taker 费率：

| 场景 | 单边 | 往返 | 打平格宽 | 建议格宽 | 每格净（20U 单格） |
|---|---|---|---|---|---|
| 合约 maker | 0.020% | 0.040% | 0.04% | 0.08%~0.10% | +0.008~0.012U |
| 合约 taker | 0.050% | 0.100% | **0.10%** | 0.15%~0.20% | +0.010~0.020U |
| 现货 taker（binance） | 0.100% | 0.200% | **0.20%** | 0.25%~0.30% | +0.010~0.020U |
| 现货 taker（gate） | 0.200% | 0.400% | **0.40%** | 0.50%~0.60% | +0.020~0.040U |

启动时的三道闸（按顺序）：

1. `GridConfig` 构造：`allow_thin_grid=False` 时，格宽 < 往返费率直接 `ValueError`
2. `apply_real_fee()`：连交易所取真实 taker，用真值**再判一次**（现货和合约差 4 倍，
   手填值判不准），不通过则退出码 2 并打印建议值
3. 控制台：`/api/fees` 把费率给前端，格宽输入框下方实时显示
   「往返 0.100% · 每格净 +0.0100U · 3.0× 费率」，低于门槛时按钮直接禁用

回测是例外：`backtest.make_config` 固定 `allow_thin_grid=True`，
因为扫 0.05% 这种薄格宽做对照实验本来就是研究需求；放行时会打一行
`已显式允许薄格宽` 的 warning，不会静默。

> 「每笔正收益」和「整体赚钱」是两件事。上面这套只保证前者；
> 后者取决于行情方向——单边熊市里多头网格怎么调格宽都是接货扛亏。

---

## 十、上线前检查清单

- [ ] 用 `--offline` 跑通流程，再用模拟盘跑满 24 小时，核对每笔成交记账与交易所一致
- [ ] 确认账户是「单向持仓」还是「双向持仓」，双向必须 `hedge_mode=True`
- [ ] 手动在网页端确认杠杆，代码里的 `set_leverage` 不一定生效
- [ ] 查当前 `funding rate`，正费率很高时不要做空头网格
- [ ] 用逐仓模式，给网格单独分配保证金，别和手动仓位混在一起
- [ ] 状态文件放持久化目录，进程用 systemd 守护，且确认 SIGTERM 能优雅退出
- [ ] 设好报警：连续下单失败、止损触发、状态文件丢失，都要能推到手机
- [ ] 第一次实盘只用总资金的 5%~10%，跑通一个完整周期再加仓

---

## 十一、已知不足 / 可以继续改的方向

1. **下单方式是轮询市价单**，吃 taker 手续费。改挂单式能省 5~10 倍手续费，但要处理订单生命周期。
2. **没有资金费率统计**，永续合约长期持仓的实际收益会低于回测。
3. **没有滑点模型**，急跌时实际成交价会明显偏离档位价。
4. **闸门按「格数」统计，不区分每格金额**。若动态调整单格金额，去化率会失真，应改成按名义金额统计。
5. **闸门没接入双向网格**。双向的开仓包含建多和开空两种，建议按「净敞口档数」监控而不是计数。
6. **没考虑最小下单量**，`order_notional` 太小时（比如 10U）可能低于交易所限制。
7. **单进程单交易对**，多标的需要自己套一层调度。
8. **回测不支持多标的组合**，也没有 walk-forward 参数稳定性检验。

---

## 十二、常用命令速查

> 两套部署形态：第八章是 **systemd 标准部署**（需要 sudo），
> 当前服务器实际是 **「家目录 + tmux」无 sudo 部署**（`install_mysql.sh` 装的）。
> 下面以当前生效的后者为主，systemd 命令单列在 `2)` 末尾。
> 路径按默认 `/home/winer/solgrid`、`~/mysql-local`。

### 1) 部署 / 安装脚本

| 脚本 | 用法 | 作用 |
|---|---|---|
| `deploy/install.sh` | `sudo bash deploy/install.sh [APP_DIR]`；`bash deploy/install.sh ~/solgrid` 无需 sudo | 装代码 + 建 venv + 渲染 systemd unit + 离线回测冒烟（7 步）。默认 `/home/winer/solgrid`，`/opt/solgrid` 被硬拒 |
| `deploy/install_mysql.sh` | `bash deploy/install_mysql.sh [APP_DIR] [MYSQL_HOME]` | **无 sudo 用户目录版 MySQL 8.0**，8 步幂等：解包 deb → 写 my.cnf → initialize → tmux `mysql` 起 mysqld → 建库账号 → 导入 `schema.sql` → 写 `dash.env` 并重启 `dash` → 接口自检 |
| `deploy/backtest.sh` | `bash deploy/backtest.sh [data/xxx.csv]` | 完整回测矩阵，产物在 `results/<时间戳>/` |
| `make_package.py` | `python make_package.py --out <路径>` | 按白名单打 tar.gz（`install_mysql.sh` 已列入白名单 + `EXECUTABLE`，755） |

模板 `sol-grid@.service` / `sol-dash.service` 里的 `__APP_DIR__`、`__APP_USER__`
由 `install.sh` 渲染，**不要直接 cp 原始模板**（否则报 `WorkingDirectory 不存在`）。
当前服务器的一次性部署顺序：同步代码 → `.venv/bin/pip install pymysql` →
`install_mysql.sh` → tmux `dash` + `mysql`。

### 2) 启停服务

**控制台 `dash`**（改 `dash.env` 后必须重启：DSN 在启动时只读一次）

```bash
H=/home/winer/solgrid
tmux kill-session -t dash
tmux new-session -d -s dash -c "$H" \
  "set -a && . ./dash.env && set +a && exec .venv/bin/python dashboard.py >> logs/dash.log 2>&1"
```

**手动重启 MySQL**（用户目录版，重点）

```bash
M=~/mysql-local

# 1) 停：必须走 mysqladmin，不能只 tmux kill-session
$M/usr/bin/mysqladmin --protocol=SOCKET --socket=$M/run/mysqld.sock -uroot shutdown
ps -ef | grep "[m]ysqld --defaults-file" || echo "已退出"

# 2) 起：推荐直接重跑幂等脚本（会顺带建库/写 DSN/重启 dash/接口自检）
bash /home/winer/solgrid/deploy/install_mysql.sh

# 或只拉起 mysqld（等价于脚本第 4 步，不碰 dash）
tmux new-session -d -s mysql -c "$M" \
  "export LD_LIBRARY_PATH=$M/usr/lib/x86_64-linux-gnu; exec $M/usr/sbin/mysqld --defaults-file=$M/my.cnf"
```

> **`tmux kill-session -t mysql` 不保证杀掉会话里的 mysqld**（它可能忽略 SIGHUP）；
> 直接再起会出现两个 mysqld，新实例卡在 `Unable to lock ./ibdata1 error: 11` 无限重试。
> 脚本已用 `mysqladmin shutdown` + pid-file 精确清理做了防护。
> 另外它**不是 systemd 服务，服务器重启后不会自动拉起**，需手动执行上面第 2 步。

**交易实例**（三种入口等价）

```bash
# a) 控制台 API（需登录 cookie + X-CSRF-Token）
#    POST /api/control        {"action":"start"|"stop", "params":{}}   单实例
#    POST /api/multi/control  {"action":"start"|"stop", "params":{}}   多路管理器
# b) CLI 多路
python multi_grid.py run --symbols SOL,BTC,ETH,HYPE,BNB --markets swap,spot \
    --mode main-dry --exchange gate --seconds 600
python multi_grid.py status ; python multi_grid.py stop
# c) 单实例
.venv/bin/python grid_single.py ... [--mysql-dsn ...] [--no-mysql]
```

停止走「`state/*.stop` 标记文件 + `SIGTERM`」，优雅退出会打印汇总；
`--no-mysql` 是子进程级落库开关。

**systemd 形态**（有 sudo 时）

```bash
sudo systemctl start|stop|restart|status sol-grid@long
sudo systemctl start|stop|restart|status sol-dash
sudo systemctl enable sol-grid@long       # 开机自启
sudo systemctl daemon-reload              # 改完 unit 必做
```

### 3) 检查命令

```bash
# 进程 / 端口 / 会话
tmux ls
ss -ltnp | grep -E "3306|33060|8787"      # 应全部只绑 127.0.0.1
ps -ef | grep -E "[m]ysqld|[d]ashboard.py|[g]rid_single|[m]ulti_grid"

# 控制台接口探针（服务器本机，密码取 DASH_PASSWORD）
cd /home/winer/solgrid && set -a && . ./dash.env && set +a
.venv/bin/python scripts/probe_api.py      # /api/state /api/multi /api/fees
.venv/bin/python scripts/probe_multi.py   # 多路 start→跑→stop 验收，会还原 profile

# 数据库
M=~/mysql-local/usr/bin/mysql; S=~/mysql-local/run/mysqld.sock
$M --protocol=SOCKET --socket=$S -uroot -t -e \
  "SELECT VERSION(),@@port,@@bind_address,@@time_zone,@@character_set_server;
   SHOW TABLES FROM solgrid;
   SELECT * FROM solgrid.v_instance_summary;"

# 日志
tail -50 ~/solgrid/logs/dash.log
tail -20 ~/solgrid/logs/multi_grid.log
ls -lt ~/solgrid/logs/single-*.log | head
tail -30 ~/mysql-local/logs/error.log
tmux capture-pane -p -t dash -S -40       # 前台输出

# 代码健康
.venv/bin/python -m py_compile *.py
PYTHONPATH=. .venv/bin/python tests/test_tp_ladder.py
md5sum common.py storage.py dashboard.py multi_grid.py grid_single.py schema.sql
```

**验收判据**：`probe_api.py` 三行全 200、`multi` 打印 `db=True`；
`probe_multi.py` 退出后 `find state/ -name "*.stop*"` 无残留、无孤儿进程；
`/api/multi` 的 `db.enabled=true` 说明 DSN 生效。

> `--mysql-dsn` 会明文出现在 `ps` 里，DSN 只放 `dash.env`(600) /
> `~/mysql-local/dsn.txt`(600)，不要写进 unit 的 `ExecStart` 或提交进代码。
