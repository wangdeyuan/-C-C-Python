# -*- coding: utf-8 -*-
"""多路启停验收（在服务器本机跑）。

做四件事，且一定会把 profile 还原：
  1. 备份当前 profile
  2. 临时改成单币种 sandbox-dry 配置
  3. 启动多路管理器 -> 等到真正开始跑 -> 停 -> 记录耗时与状态
  4. 还原 profile

用法：
    set -a && . ./dash.env && set +a
    .venv/bin/python scripts/probe_multi.py [端口]
"""
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.request

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
BASE = f"http://127.0.0.1:{PORT}"
PASSWORD = os.environ.get("DASH_PASSWORD", "")


def make_caller():
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    csrf = {"v": ""}

    def call(path, payload=None):
        headers = {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
            if csrf["v"]:
                headers["X-CSRF-Token"] = csrf["v"]
        req = urllib.request.Request(
            BASE + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers=headers,
        )
        try:
            with opener.open(req, timeout=180) as resp:
                body = json.loads(resp.read().decode())
                if isinstance(body, dict) and body.get("data", {}).get("csrf"):
                    csrf["v"] = body["data"]["csrf"]
                return resp.status, body
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            try:
                return exc.code, json.loads(raw)
            except Exception:
                return exc.code, {"raw": raw[:200]}

    return call


def main() -> int:
    if not PASSWORD:
        print("缺少 DASH_PASSWORD")
        return 2
    call = make_caller()
    status, body = call("/api/login", {"password": PASSWORD})
    if status != 200:
        print("登录失败", status, body)
        return 2

    _, st = call("/api/state")
    original = (st.get("data") or {}).get("profile") or {}
    print("原 profile:", {k: original.get(k) for k in
                        ("mode", "exchange", "symbol", "market", "grid_pct",
                         "multi_symbols", "multi_markets", "max_levels")})

    trial = dict(original)
    trial.update({"mode": "sandbox-dry", "exchange": "gate", "multi_symbols": "SOL",
                  "multi_markets": "swap", "grid_pct": 0.0015, "notional": 20.0,
                  "max_levels": 12, "interval": 3.0})
    status, body = call("/api/profile", {"params": trial})
    print("临时 profile:", status, body.get("ok"), body.get("error") or "")

    try:
        status, body = call("/api/multi/control", {"action": "start", "params": {}})
        print("multi start:", status, json.dumps(body.get("data") or body.get("error"),
                                                 ensure_ascii=False)[:200])
        started = time.time()
        for i in range(30):
            time.sleep(2)
            _, st = call("/api/multi")
            rows = [r for r in (st.get("data") or {}).get("instances") or []]
            active = [r for r in rows if r.get("status") in ("running", "starting")]
            if not active:
                continue
            if all(r.get("status") == "running" for r in active):
                print(f"  两路/单路已运行 t+{time.time()-started:.0f}s:",
                      [(r["instance_key"], r["status"]) for r in active])
                break
        time.sleep(12)
        _, st = call("/api/multi")
        agg = (st.get("data") or {}).get("aggregate") or {}
        print("  运行中汇总:", {k: agg.get(k) for k in ("instances", "running", "open_levels", "realized")})

        t0 = time.time()
        status, body = call("/api/multi/control", {"action": "stop", "params": {}})
        print(f"multi stop: {status} 耗时 {time.time()-t0:.1f}s ->",
              json.dumps(body.get("data") or body.get("error"), ensure_ascii=False)[:200])
        time.sleep(3)
        _, st = call("/api/multi")
        data = st.get("data") or {}
        print("  停止后 manager.running=", (data.get("manager") or {}).get("running"))
        for r in data.get("instances") or []:
            print("   ", r.get("instance_key"), r.get("status"),
                  "closes=", r.get("close_cnt"), "stop_reason=", r.get("stop_reason"))
    finally:
        status, body = call("/api/profile", {"params": original})
        print("还原 profile:", status, body.get("ok"), body.get("error") or "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
