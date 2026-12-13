# QUICKSTART — 到 Ubuntu 上先跑这 6 条

整个包已经验证过可以离线运行（不联网、不下单）。按顺序执行即可，每条都有预期输出。

---

## 0. 前置：只需要 python3

```bash
python3 -V          # 需要 3.9 及以上
```

缺的话：`sudo apt update && sudo apt install -y python3 python3-venv rsync`

---

## 1. 上传并解压

在你自己的电脑上：

```bash
scp sol_grid_20261212.tar.gz user@你的服务器IP:~/
```

在服务器上：

```bash
tar -xzf sol_grid_20261212.tar.gz
cd sol_grid
ls
```

预期看到：`common.py grid_single.py grid_dual.py monitor.py backtest.py fetch_data.py`
`README.md QUICKSTART.md data/ deploy/ requirements.txt`

> 如果 `ls` 看到文件全是灰的、`bash deploy/*.sh` 报 `bad interpreter: /bin/bash^M`，
> 说明文件被 Windows 的换行符污染了。本包已转成 LF，正常不会出现；
> 万一遇到：`sed -i 's/\r$//' deploy/*.sh *.py`

---

## 2. 先离线自检（不装任何依赖，5 秒）

```bash
python3 backtest.py --scenario oscillate --direction both
```

预期：打印一张「做多 vs 做空」的对比表，两者都是正数（震荡市）。

**这一步不需要 ccxt、不需要联网。** 如果这步就失败，是 Python 版本或文件损坏问题，
跟交易所无关，先解决这个再往下走。

---

## 3. 一键安装（建 venv、建目录、装依赖、冒烟测试）

```bash
bash deploy/install.sh ~/solgrid        # 装到家目录，不需要 sudo
# 或者装成常驻服务（默认装到 /home/winer/solgrid，运行用户 winer）：
# sudo bash deploy/install.sh
```

预期最后打印「✓ 回测通过，代码可用」。

> 装依赖那步要连 PyPI。脚本会在官方源失败时**自动改用清华镜像**重试，
> 也可以自己指定：`PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple bash deploy/install.sh ~/solgrid`
>
> 如果服务器完全出不去，直接跳过本步——回测只依赖标准库，
> `ccxt` 只有下载数据和实盘才需要，用系统 `python3 backtest.py ...` 一样跑。

---

## 4. 跑完整回测矩阵

```bash
# 用包里自带的真实 SOL 数据（Gate.io 现货，已校验无缺口）
bash deploy/backtest.sh data/sol_15m.csv
```

或者用合成行情对比五种形态：

```bash
bash deploy/backtest.sh
```

输出在 `results/<时间戳>/`：
- `*.txt` —— 每个场景的表格，人看
- `metrics.csv` —— 所有场景汇总，Excel / pandas 用
- `trades_*.csv` —— 逐笔成交明细，画资金曲线用

**包里三份真实数据**（都来自 Gate.io 现货，UTC 时间，无缺口）：

| 文件 | 周期 | 根数 | 覆盖 | 行情 |
|---|---|---|---|---|
| `data/sol_1m.csv` | 1m | 9900 | 6.9 天 | 53.3 ~ 63.2，宽幅震荡 |
| `data/sol_15m.csv` | 15m | 9900 | 103 天 | 102.7 → 57.8，**-43.75%** |
| `data/sol_1h.csv` | 1h | 9900 | 413 天 | 194.5 → 57.8，**-70.28%** |

`data/sample_sol_1m.csv` 是合成的 1440 行（震荡→下跌→V 型），只用于跑通流程。

---

## 5. 想要更多/更新的数据

```bash
python3 fetch_data.py --check                        # 先看哪个交易所连得上
python3 fetch_data.py --exchange gate --days 7 --timeframe 1m --out data/sol_1m.csv
```

**注意网络**：国内机房访问 binance / okx / bybit 基本全部超时，**gate 通常可直连**。
实测本机 6 个交易所只有 gate 通。连不上的三条出路写在 `fetch_data.py` 顶部的注释里。

---

## 6. 起服务（模拟盘，不真实下单）

```bash
sudo cp deploy/sol-grid@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start sol-grid@long
sudo journalctl -u sol-grid@long -f
```

日志同时写到 `logs/single-long.log`，grep 标签即可定位：

```bash
grep '\[汇总\]' logs/single-long.log     # 退出时的完整复盘（盈亏/胜率/峰值敞口/回撤）
grep '\[心跳\]' logs/single-long.log     # 进程还活着吗
grep '\[开仓\]\|\[平仓\]' logs/single-long.log | tail -20
```

**默认就是 `dry_run`（模拟盘）**，只有显式加 `--live` 才是实盘。改实盘前务必读完 README 第九节。

不想敲命令就用网页控制台（能启停、看持仓/成交/盈亏/日志）：

```bash
export DASH_PASSWORD='至少10位的密码'
python3 dashboard.py            # 浏览器开 http://127.0.0.1:8787
```

接币安（测试网 → 测试网实盘 → 主网）看 **[BINANCE.md](BINANCE.md)**，最短路径是这三条：

```bash
python3 check_binance.py --sandbox                              # 体检：网络/时钟/合约规格，只读不下单
python3 grid_single.py --sandbox --base-price 0                 # 测试网模拟盘
python3 grid_single.py --sandbox --live --base-price 0 --max-levels 8   # 测试网实盘（假钱真撮合）
```

`--base-price 0` 是「自动取当前价」，别照抄示例里的 150。
国内实测测试网可直连，主网要 `--proxy http://127.0.0.1:7890`。

---

## 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `bad interpreter: /bin/bash^M` | 换行符是 CRLF | `sed -i 's/\r$//' deploy/*.sh` |
| `ModuleNotFoundError: ccxt` | 没装依赖 | 回测不需要它；实盘/下载数据才要：`pip install -r requirements.txt` |
| `每次都是 RequestTimeout` | 交易所被墙 | `python3 fetch_data.py --check`，用能通的那个，或配 `--proxy` |
| `results/` 里没有文件 | 参数写错或数据为空 | 先单跑 `python3 backtest.py --csv data/sol_15m.csv` 看报错 |
| 收益率是 0 / 一笔都没成交 | 基准价离行情太远，网格没覆盖到 | 加 `--base-price` 或换数据段；回测默认用第一根价格做基准 |
| `systemctl start` 后立刻 failed，提示 `__APP_DIR__` 不存在 | 装的是未渲染的模板 | 用 `install.sh` 渲染后的文件：`cp <安装目录>/deploy/sol-grid@.service /etc/systemd/system/` |

---

## 一句话提醒

回测里 **-43.75% 的行情会让做多亏掉 -330U、做空赚 +131U**（同一套参数）。
单向网格的盈亏是行情方向决定的，不是参数决定的。先把方向选对，再谈调参。
