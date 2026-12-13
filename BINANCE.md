# 接入币安：从体检到实盘（含测试网）

这份文档只回答一件事：**怎么把这套网格真正连到币安上跑起来**，并且按「风险从低到高」分三步走。
不要跳步。测试网上的 bug 是免费的，主网上的 bug 是按 U 计费的。

| 阶段 | 命令关键参数 | 花钱吗 | 撮合真实吗 | 用来验证什么 |
|---|---|---|---|---|
| ① 测试网模拟盘 | `--sandbox` | 否 | 只读行情 | 代码能不能跑、网格铺得对不对 |
| ② 测试网实盘 | `--sandbox --live` | 否（假钱） | **真实撮合** | 下单/平仓/精度/杠杆/持仓模式这条路通不通 |
| ③ 主网实盘 | `--live`（+ 代理） | 是 | 真实 | 只在 ①② 都跑通后才做 |

---

## 零、先体检（30 秒，不下单）

```bash
python check_binance.py --sandbox          # 检查测试网
python check_binance.py                    # 检查主网
python check_binance.py --proxy http://127.0.0.1:7890 --notional 20
```

它会按顺序问四个问题，**不会下单、不会改杠杆、不会改持仓模式**：

```
[OK]   1/4 网络与行情：SOL/USDT:USDT 最新价 57.6800
[OK]   2/4 时钟偏移：偏差 +29 ms
[OK]   3/4 合约规格：SOLUSDT type=swap linear=True contractSize=1.0
                     最小下单量=0.01  最小名义额=5.0 USDT  数量精度=0.01
[注意] 4/4 账户与持仓：未检测到 API 密钥，跳过账户检查
```

第 3 关是网格最常翻车的地方：`--notional 20` 换算成 SOL 只有 0.34 个，
看着没问题，但如果交易所最小名义额是 5U、最小下单量是 0.05 个，你就会被 `-4164` 拒单。
体检会直接把「该调到多少」算给你。

---

## 一、开通币安合约测试网（不需要 KYC、不需要真钱）

1. 打开 <https://testnet.binancefuture.com>，用 **GitHub 账号**登录（测试网只认 GitHub）。
2. 页面下方有个「获取测试 USDT」的水龙头按钮，领几千 U 的假钱。领多了会限流，等一会儿再领。
3. 进入 **API Key** 标签页 → 生成密钥。测试网密钥和主网密钥**完全不通用**，别混。
4. 导出到环境变量（只在这个终端有效，关掉就没了）：

```bash
export BINANCE_KEY=测试网的key
export BINANCE_SECRET=测试网的secret
```

> 为什么一定要用环境变量，而不是写进命令行参数：
> 命令行会留在 `~/.bash_history` 和 `ps aux` 里，同机器上任何账号都能看到，等于把密钥贴在公告板上。
> 代码里 `build_config()` 只从环境变量读，没提供 `--key` 参数，是故意的。

---

## 二、① 测试网模拟盘：先确认网格铺得对

```bash
python grid_single.py --sandbox --base-price 0
```

`--base-price 0` 的意思是「自动取启动时的最新价」。**这一条很重要**：

> 代码里的默认基准价 150 是早期示例值，跟当前行情无关。
> 实测 2026-12 中旬 SOL 在 **57.7** 附近（Gate 主网 57.75、币安测试网 57.68，两边基本同步）。
> 如果照抄 `--base-price 150` 启动，网格区间会是 [122.8, 183.1]，
> 而当前价 57.7 落在区间**外面**，结果就是：策略一直打印「价格在区间外，禁止开仓」，一单不成交。
> 这不是代码坏了，是基准价写死了。
>
> 同理，**不要为了「让测试网成交」去改基准价** —— 测试网价格和真实市场大体同步，
> 觉得价格不对，先查是不是自己填了一个陈年数字。

正常启动应该看到（节选实测日志）：

```
基准价已自动设为最新价 57.6900（交易所=binance，测试网）
已连接 binance（测试网）  账户类型=swap(合约)  代理=直连
标的=SOL/USDT:USDT  交易所=binance(测试网)  模式=测试网-模拟盘  方向=long
基准价=57.6900  格宽=0.400%  档数=下50/上50
价格区间=[47.2136, 70.4346]  共 101 档
[开仓] 买入开多 第50档 @ 57.6700  档位价=57.6900  数量=0.3468  金额=20.00U
```

注意 `模式=测试网-模拟盘`：日志里把「主网/测试网」和「模拟/实盘」分开写，
就是为了避免几天后翻日志时分不清那几百笔成交是真钱还是假钱。

---

## 三、② 测试网实盘：验证下单链路（假钱真撮合）

这一步才真正走私有接口：签名、下单、查持仓、设杠杆、平仓。

```bash
# 单格 20U，最多 8 档，格宽 0.5%，只做多，先跑 10 分钟
python grid_single.py --sandbox --live --base-price 0 \
    --notional 20 --max-levels 8 --grid-pct 0.005 --interval 3
```

同时打开测试网网页端的 **持仓 / 委托历史**，逐条对：

| 日志里说的 | 网页端应该看到 |
|---|---|
| `[开仓] 买入开多 第N档` | 一笔 BUY 市价成交，数量一致 |
| `[平仓] 卖出平多 第N档` | 一笔 SELL 成交（reduceOnly） |
| `[状态] 持仓 k 档 | 成本 xx.xxU` | 持仓数量 = 各档数量之和，方向 LONG |

**对不上就是有 bug**，别急着上主网。最常见的三种对不上：

1. **数量取整**：日志数量 0.3468、实际成交 0.34 —— 这是 `amount_to_precision` 按 0.01 取整，正常。
2. **`-4061 position side does not match`**：账户是双向持仓，但代码没传 `positionSide`。加 `--hedge-mode`。
3. **`-4164 notional must be no smaller than 5`**：单格金额太小。提高 `--notional`（实测测试网 SOL 最小 5U）。

停下来的方式：`Ctrl+C`。程序会捕获 `SIGINT/SIGTERM`，先打完汇总（成交笔数、手续费、最大回撤）
再退出，状态文件 `state_single_long.json` 已落盘，下次启动会接着上一轮的持仓继续算。

---

## 四、③ 主网实盘

### 4.1 网络：主网基本必须走代理

实测（国内网络）：

| 目标 | 直连结果 |
|---|---|
| `testnet.binancefuture.com` | **通**（200） |
| `fapi.binance.com`（主网合约） | 超时（000） |
| `api.binance.com`（主网现货） | 超时（000） |

所以：**测试网可以裸跑，主网要代理**。三种给代理的方式，优先级从高到低：

```bash
python grid_single.py --live --proxy http://127.0.0.1:7890 --base-price 0
HTTPS_PROXY=http://127.0.0.1:7890 python grid_single.py --live --base-price 0
# systemd 里写 Environment=HTTPS_PROXY=http://127.0.0.1:7890
```

代码只往 ccxt 的 `proxies` 里塞代理，不同时设 `httpProxy`/`httpsProxy` ——
ccxt 4.x 两者同时存在会抛 `conflicting proxy settings`，这是踩过的坑。
`proxy` 必须以 `http://` / `https://` / `socks` 开头，写错在启动第一秒就 `ValueError`，
不会让你等到「一直拉不到行情」才发现。

### 4.2 密钥：三个权限开关

| 权限 | 要不要开 | 原因 |
|---|---|---|
| 合约交易（Enable Futures） | **要** | 不开无法下单 |
| 提现（Enable Withdrawals） | **绝对不要** | 密钥泄露时对方也提不走钱 |
| IP 白名单 | **强烈建议** | 把服务器出口 IP 加进去，别处用同一把密钥会被拒 |

代码只做「开仓/平仓/查持仓/设杠杆」，不需要提现权限。这是设计底线。

### 4.3 首跑参数：先小到不像话

```bash
export BINANCE_KEY=主网key BINANCE_SECRET=主网secret
python check_binance.py --proxy http://127.0.0.1:7890 --notional 20   # 再体检一次

python grid_single.py --live --base-price 0 \
    --notional 20 --max-levels 3 --grid-pct 0.008 --stop-loss 0.10 \
    --proxy http://127.0.0.1:7890
```

`--max-levels 3` 意味着最多同时扛 60U 敞口，亏光了也就 60U。
跑够 24 小时、对完账、确认日志和网页端一致，再逐步放大到回测用的参数。

---

## 五、报错对照表（按出现频率排序）

| 日志里的报错 | 真实原因 | 怎么改 |
|---|---|---|
| `行情获取失败，本轮改用本地模拟价格` | 主网被墙 / 代理没生效 | 加 `--proxy`；或先用 `--sandbox` |
| `实盘模式下拒绝使用模拟价格（本轮跳过）` | **保护生效**：实盘拉不到行情就跳过本轮，绝不用假价下单 | 修网络，不要试图关掉这个保护 |
| `-1021 Timestamp for this request is outside of the recvWindow` | 本机时钟偏了 >1s | `sudo timedatectl set-ntp true`，用 `check_binance.py` 看偏差 |
| `-2015 Invalid API-key, IP, or permissions` | 密钥错 / IP 不在白名单 / 没开合约权限 | 逐项核对；测试网密钥不能用于主网 |
| `-4061 Order's position side does not match` | 账户双向持仓，但没传 `positionSide` | 加 `--hedge-mode` |
| `-4164 Order's notional must be no smaller than 5` | 单格金额太小 | 提高 `--notional` |
| `-1111 Precision is over the maximum` | 数量/价格精度超限 | 代码已用 `amount_to_precision` 处理，出现说明该交易对精度特殊，需要人工确认 |
| `-2019 Margin is insufficient` | 保证金不足 | 降 `--max-levels` 或降杠杆；网格是逆势加仓，别满仓 |
| `conflicting proxy settings` | 同时设了 `proxies` 和 `httpProxy` | 只保留 `proxies`（代码已处理） |
| `418 / 429 too many requests` | 轮询太快 | 提高 `--interval`；ccxt 的 `enableRateLimit` 已开 |

---

## 六、上线检查清单

跑主网之前，逐条打勾：

- [ ] `check_binance.py` 四关全绿（含账户那关）
- [ ] 有 `--base-price 0`（或手动填了**当前**价格，不是文档里的 150）
- [ ] `--max-levels` × `--notional` = 你能承受亏光的钱，不是「账户里有多少」
- [ ] 杠杆 ≤ 5（`--leverage`），默认 3
- [ ] `--stop-loss` 有效（默认 15%，跌破最低档再跌 15% 全平停机）
- [ ] 密钥只开了合约权限，没开提现，绑了 IP 白名单
- [ ] 状态文件 `state_single_long.json` / `state_single_short.json` 分开（多空同跑时尤其重要）
- [ ] 日志目录是绝对路径（systemd 下相对路径会落到 `/` 或 `/root`）
- [ ] 用 `systemd` 托管而不是 `nohup`：进程挂了会自愈，`SIGTERM` 能触发优雅退出

systemd 模板已经有 `%i` 变量，主网 + 代理 + 测试网都通过 `grid.env` 传：

```bash
# /home/winer/solgrid/grid.env（chmod 600）
BINANCE_KEY=xxx
BINANCE_SECRET=yyy
HTTPS_PROXY=http://127.0.0.1:7890

sudo systemctl start sol-grid@long     # 起做多
sudo journalctl -u sol-grid@long -f    # 看日志
```

---

## 七、在服务器上用 systemd 跑测试网

主网和测试网**共用一个 unit 文件**，靠 `grid.env` 里的 `EXTRA_ARGS` 切换，
不用维护两份几乎一样的 `.service`：

```bash
# /home/winer/solgrid/grid.env（chmod 600）
BINANCE_KEY=测试网key
BINANCE_SECRET=测试网secret
EXTRA_ARGS=--sandbox --state-file /home/winer/solgrid/state/test_long.json
```

```bash
sudo systemctl restart sol-grid@long
sudo journalctl -u sol-grid@long -n 30
```

确认日志第一行是 `模式=测试网-模拟盘` 或 `测试网-实盘`，而不是 `主网-实盘`。

为什么 `EXTRA_ARGS` 里要再写一次 `--state-file`：
unit 里已经把 `--state-file /home/winer/solgrid/state/state_%i.json` 写死（主网账本），
`EXTRA_ARGS` 追加在后面，argparse 取**最后一个**同名参数，于是测试网用独立账本
`test_long.json`。不这样写的话，测试网跑出来的假仓会被主网启动时读进来，
然后拿着假仓去主网平仓——这是切换环境最贵的一次教训。

想切回主网：把 `EXTRA_ARGS` 清空（`EXTRA_ARGS=`），密钥换回主网密钥，重启。

---

## 八、更新已有部署（增量替换，不动账本和密钥）

改过代码后不需要重装 venv、不需要重跑 `install.sh`，只换文件重启：

```bash
# 本机
scp sol_grid_20261212.tar.gz root@<服务器IP>:/tmp/

# 服务器：解到临时目录，只挑要换的文件
mkdir -p /tmp/sg && tar -xzf /tmp/sol_grid_20261212.tar.gz -C /tmp/sg
sudo cp /tmp/sg/sol_grid/{common.py,grid_single.py,grid_dual.py,check_binance.py} /home/winer/solgrid/
sudo chown winer:winer /home/winer/solgrid/*.py

# 单元文件有改动（新增 EXTRA_ARGS 插槽）才需要这两步
# 注意：仓库里的 .service 是模板（含 __APP_DIR__ 占位符），不能直接 cp，
#      必须先渲染。最省事的做法是重跑一次 install.sh（它只覆盖代码，
#      不动 state/logs/grid.env）：
sudo bash /tmp/sg/sol_grid/deploy/install.sh
sudo cp /home/winer/solgrid/deploy/sol-grid@.service /etc/systemd/system/
sudo cp /home/winer/solgrid/deploy/sol-dash.service   /etc/systemd/system/
sudo systemctl daemon-reload

sudo systemctl restart sol-grid@long
/home/winer/solgrid/.venv/bin/python /home/winer/solgrid/check_binance.py --sandbox
```

不应该被覆盖的东西（所以只挑 4 个文件，别整目录 rsync）：

| 文件 / 目录 | 为什么不能覆盖 |
|---|---|
| `grid.env` | 里面是真密钥 |
| `state/*.json` | 账本：持仓、已实现盈亏、开机次数 |
| `logs/` | 交易流水，出问题时的唯一证据 |
| `.venv/` | 依赖没变，重建纯浪费时间 |

依赖没有变化（仍然只有 `ccxt`），所以不用 `pip install`；`requirements.txt` 里的
`ccxt>=4.2.0` 已经覆盖本次用到的 `set_sandbox_mode` / `proxies` / `binanceusdm`。

---

## 九、命令速查

```bash
# 体检
python check_binance.py --sandbox                          # 测试网
python check_binance.py --proxy http://127.0.0.1:7890       # 主网

# ① 测试网模拟盘（不下单）
python grid_single.py --sandbox --base-price 0

# ② 测试网实盘（假钱，真下单）
python grid_single.py --sandbox --live --base-price 0 --notional 20 --max-levels 8

# ② 测试网做空
python grid_single.py --sandbox --live --direction short --base-price 0 --max-levels 8

# ② 双向（改 grid_dual.py 里的 sandbox=True / dry_run=False）
python grid_dual.py

# ③ 主网实盘（小额）
python grid_single.py --live --base-price 0 --notional 20 --max-levels 3 \
    --proxy http://127.0.0.1:7890

# 现货而不是合约（符号去掉冒号，代码会自动切 spot 账户类型）
python grid_single.py --sandbox --symbol SOL/USDT --base-price 0

# 换交易所（只对支持该符号的所）
python grid_single.py --exchange okx --symbol SOL/USDT:USDT --base-price 0
```

> 合约符号带结算币：`SOL/USDT:USDT`。现货是 `SOL/USDT`。
> 代码用「有没有冒号」自动判断账户类型（swap / spot），
> 币安合约会自动切到 `binanceusdm` 类，避免为了加载现货 markets 去请求被墙的 `api.binance.com`。
