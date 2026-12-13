#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""make_package.py — 把 sol_grid 打成可直接 scp 到 Ubuntu 的 tar.gz。

为什么用 Python 的 tarfile 而不是命令行 tar：
    1) 权限位。Windows 上 chmod 基本不生效，命令行 tar 只能写全局 --mode，
       没法「.sh 给 755、其余给 644」。tarfile 可以逐文件指定，
       能在 Windows 上打出和 Linux 上完全一致的包。
    2) 可复现。显式按文件名排序，同一个目录重复打包得到同样的顺序，
       对比两次包是否一致时不会被无意义的顺序差异干扰。
    3) 换行符。打包前再扫一遍，发现 CRLF 直接失败退出——
       与其让用户到服务器上遇到 `bad interpreter: /bin/bash^M`，
       不如在这里就拦住。

用法：
    python make_package.py                    # 输出 sol_grid_YYYYMMDD.tar.gz
    python make_package.py --out /tmp/x.tgz
"""

from __future__ import annotations

import argparse
import datetime
import os
import sys
import tarfile
from typing import List, Tuple

# 打进包里的文件（相对 sol_grid/ 的路径）。
# 白名单而不是黑名单：新增文件时忘了加进来会「静默缺失」，
# 但至少不会像黑名单那样把 logs/、state_*.json、__pycache__ 一起打进去。
INCLUDE: Tuple[str, ...] = (
    "common.py",
    "grid_single.py",
    "grid_dual.py",
    "monitor.py",
    "backtest.py",
    "fetch_data.py",
    "check_binance.py",
    "dashboard.py",
    "flatten.py",
    "backtest_runner.py",
    "run_demo.py",
    "run_monitor_demo.py",
    "requirements.txt",
    "README.md",
    "BINANCE.md",
    "QUICKSTART.md",
    "docs/dashboard-preview.png",
    "webui/index.html",
    "webui/app.js",
    "webui/style.css",
    "data/sol_1m.csv",
    "data/sol_15m.csv",
    "data/sol_1h.csv",
    "data/sample_sol_1m.csv",
    "deploy/install.sh",
    "deploy/backtest.sh",
    "deploy/install_mysql.sh",
    "deploy/sol-grid@.service",
    "deploy/grid.env.example",
    "deploy/sol-dash.service",
    "deploy/dash.env.example",
)

# 需要可执行位的文件。systemd 单元不需要（被 systemd 读取，不直接执行），
# 但 .sh 必须能 ./deploy/install.sh 这样直接跑。
EXECUTABLE = ("deploy/install.sh", "deploy/backtest.sh", "deploy/install_mysql.sh")

# 需要检查换行符的文本文件（CSV 也查，虽然它是我们生成的、肯定是 LF）
TEXT_SUFFIX = (".py", ".sh", ".md", ".txt", ".service", ".example", ".csv")


def collect(root: str) -> List[str]:
    """校验白名单里的文件都存在，返回实际路径列表。"""
    missing = [p for p in INCLUDE if not os.path.isfile(os.path.join(root, p))]
    if missing:
        raise SystemExit("缺少文件，无法打包：\n  " + "\n  ".join(missing))
    return list(INCLUDE)


def assert_lf(root: str, files: List[str]) -> None:
    """确认没有 CRLF。有就中止，不打好包再让人去踩坑。"""
    bad = []
    for rel in files:
        if not rel.endswith(TEXT_SUFFIX):
            continue
        with open(os.path.join(root, rel), "rb") as fh:
            raw = fh.read()
        if b"\r\n" in raw:
            bad.append((rel, raw.count(b"\r\n")))
    if bad:
        print("[错误] 以下文件是 CRLF 换行，到 Linux 上会报 bad interpreter：")
        for rel, n in bad:
            print(f"  {rel}  {n} 处")
        print("请先转成 LF 再打包：sed -i 's/\\r$//' <文件>")
        raise SystemExit(1)


def build(root: str, out_path: str, arc_root: str) -> None:
    files = collect(root)
    assert_lf(root, files)

    if os.path.exists(out_path):
        os.remove(out_path)

    with tarfile.open(out_path, "w:gz") as tar:
        for rel in sorted(files):
            full = os.path.join(root, rel)
            info = tar.gettarinfo(full, arcname=f"{arc_root}/{rel}")
            # 关键：显式指定权限位。
            # 目录在解压时由 tar 自动创建（755），这里只需要管文件。
            info.mode = 0o755 if rel in EXECUTABLE else 0o644
            # 去掉 Windows 的用户/组信息，避免解压时出现奇怪的 uid 提示
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            with open(full, "rb") as fh:
                tar.addfile(info, fh)

    size = os.path.getsize(out_path)
    print(f"已生成: {out_path}")
    print(f"大小:   {size / 1024:.0f} KB   文件数: {len(files)}   顶层目录: {arc_root}/")
    print("\n内容：")
    for rel in sorted(files):
        mark = "755" if rel in EXECUTABLE else "644"
        n = os.path.getsize(os.path.join(root, rel))
        print(f"  {mark}  {n:>8}  {rel}")


def main() -> int:
    ap = argparse.ArgumentParser(description="打包 sol_grid 为 tar.gz")
    ap.add_argument("--out", default=None, help="输出路径，默认 ../sol_grid_YYYYMMDD.tar.gz")
    ap.add_argument("--name", default=None, help="包内顶层目录名，默认 sol_grid")
    args = ap.parse_args()

    root = os.path.dirname(os.path.abspath(__file__))
    stamp = datetime.datetime.now().strftime("%Y%m%d")
    out = args.out or os.path.join(os.path.dirname(root), f"sol_grid_{stamp}.tar.gz")
    build(root, out, args.name or "sol_grid")
    return 0


if __name__ == "__main__":
    sys.exit(main())
