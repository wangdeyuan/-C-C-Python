# -*- coding: utf-8 -*-
"""控制台接口探针：登录后依次打 /api/state /api/multi /api/fees，打印关键字段。

用途：部署到服务器后，从服务器本机（127.0.0.1）验证控制台是否真的能用，
不依赖浏览器，也不用把 8787 暴露到公网。

用法：
    set -a && . ./dash.env && set +a
    .venv/bin/python scripts/probe_api.py            # 默认 127.0.0.1:8787
    .venv/bin/python scripts/probe_api.py 8788       # 指定端口
密码取自环境变量 DASH_PASSWORD。
"""
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.request


def main() -> int:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
    base = f"http://127.0.0.1:{port}"
    password = os.environ.get("DASH_PASSWORD", "")
    if not password:
        print("缺少 DASH_PASSWORD 环境变量")
        return 2

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def call(path, payload=None, csrf=None):
        headers = {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if csrf:
            headers["X-CSRF-Token"] = csrf
        req = urllib.request.Request(
            base + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers=headers,
        )
        try:
            with opener.open(req, timeout=120) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            body = exc.read().decode()
            try:
                return exc.code, json.loads(body)
            except Exception:
                return exc.code, {"raw": body[:200]}

    status, body = call("/api/login", {"password": password})
    csrf = (body.get("data") or {}).get("csrf", "")
    print(f"login        {status} csrf={'有' if csrf else '无'}")

    status, body = call("/api/state")
    data = body.get("data") or {}
    if data:
        grid = data.get("grid") or {}
        price = data.get("price") or {}
        run = data.get("run") or {}
        prof = data.get("profile") or {}
        acct = data.get("account") or {}
        print(f"state        {status} ok={body.get('ok')} "
              f"levels={grid.get('count')} price={price.get('last')} "
              f"running={run.get('running')} grid_pct={prof.get('grid_pct')} "
              f"tp_mode={prof.get('tp_mode')} max_levels={acct.get('max_levels')}")
    else:
        print(f"state        {status} {json.dumps(body, ensure_ascii=False)[:300]}")

    status, body = call("/api/multi")
    data = body.get("data") or {}
    if data:
        agg = data.get("aggregate") or {}
        db = data.get("db") or {}
        rows = data.get("instances") or []
        print(f"multi        {status} manager_running={data.get('manager', {}).get('running')} "
              f"db={db.get('enabled')} rows={len(rows)} "
              f"realized={agg.get('realized')} open_levels={agg.get('open_levels')}")
        stale = [r.get("instance_key") for r in rows if r.get("stale")]
        if stale:
            print(f"             stale 行: {stale}")
    else:
        print(f"multi        {status} {json.dumps(body, ensure_ascii=False)[:300]}")

    status, body = call("/api/fees?exchange=gate")
    print(f"fees(gate)   {status} {json.dumps(body.get('data') or body.get('error'), ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
