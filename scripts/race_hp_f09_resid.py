#!/usr/bin/env python3
"""hivepress-09 · 并发双请求脚本：同一蜜桶余量扣减令牌互斥复现。

用法（默认打本地 uvicorn 13040）：
    HIVEPRESS_BASE=http://127.0.0.1:13040 python scripts/race_hp_f09_resid.py

脚本走完整 HTTP 链路：
  登录 keeper → 接通空桩 → 锁群开摇结场封桶（桶余 30kg）→ 采样出正式证
  → 两个线程同时各请 20kg（合计 40 > 30）
正确口径（甲写法）：一胜一败，正式扣余区只有一条，桶余停在 10，绝不负数。
事故口径：双绿，正式区两条，桶余被扣成 -10。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.environ.get("HIVEPRESS_BASE", "http://127.0.0.1:13040").rstrip("/")
BARRIER = threading.Barrier(2)


def call(method: str, path: str, token: str | None = None, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
        except Exception:
            payload = {"detail": e.reason}
        return e.code, payload


def main() -> int:
    status, payload = call("POST", "/api/login", body={
        "login_name": "keeper", "password": "hive-demo"})
    if status != 200:
        print(f"登录失败: {status} {payload}")
        return 2
    token = payload["token"]
    h = token

    call("PATCH", "/api/stubs/humid", h, {"linked": True, "last_rh": 52})
    call("PATCH", "/api/stubs/optics", h, {"linked": True, "last_brix": 81.5})

    supers = call("GET", "/api/supers?colony_id=2", h)[1]
    sess = call("POST", "/api/sessions", h, {
        "session_code": "EX-RACE-F09", "colony_id": 2,
        "super_ids": [supers[0]["id"]], "note": "争用复现"})
    if sess[0] != 200:
        print(f"开场失败（可能种子已被占用，换库重跑）: {sess}")
        return 2
    session_id = sess[1]["id"]
    fill = call("POST", "/api/fills", h, {
        "fill_code": "F-RACE-F09", "session_id": session_id,
        "drum_id": 1, "kg_filled": 30, "as_shadow": False})[1]
    fill_id = fill["id"]
    call("POST", f"/api/sessions/{session_id}/close", h)
    call("POST", f"/api/fills/{fill_id}/seal", h)
    call("POST", "/api/samples", h, {
        "fill_id": fill_id, "moisture_pct": 17.5, "brix": 81.0})
    ticket = call("POST", "/api/grades", h, {
        "ticket_code": "G-RACE-F09", "fill_id": fill_id, "as_shadow": False})[1]
    ticket_id = ticket["id"]

    def fire(cut_code: str):
        BARRIER.wait(timeout=15)
        return call("POST", "/api/outbound", h, {
            "cut_code": cut_code, "drum_id": 1,
            "ticket_id": ticket_id, "kg_out": 20})

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(fire, "OUT-RACE-F09-1")
        f2 = pool.submit(fire, "OUT-RACE-F09-2")
        r1, r2 = f1.result(), f2.result()

    print(f"请求1: {r1[0]} {r1[1]}")
    print(f"请求2: {r2[0]} {r2[1]}")
    cuts = call("GET", "/api/outbound", h)[1]
    race_cuts = [c for c in cuts if c["cut_code"] in ("OUT-RACE-F09-1", "OUT-RACE-F09-2")]
    drum = next(d for d in call("GET", "/api/drums", h)[1] if d["id"] == 1)
    print(f"正式扣余区争用单据数: {len(race_cuts)}（期望 1）")
    print(f"桶余: {drum['residual_kg']}（期望 10.0，禁止负数）")

    statuses = sorted((r1[0], r2[0]))
    # 一胜一败即正确：败方 409（令牌互斥）或 400（持锁重读判超余），禁止双 2xx。
    one_green = statuses[0] == 200 and statuses[1] in (400, 409)
    ok = (
        one_green
        and len(race_cuts) == 1
        and abs(float(drum["residual_kg"]) - 10.0) < 1e-9
    )
    print("结果:", "通过 · 超桶余量禁出库扣减生效（败方正式区零增）" if ok else "事故 · 双绿超扣/脏写")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
