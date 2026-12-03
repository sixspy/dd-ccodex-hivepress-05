#!/usr/bin/env python3
"""hivepress-05 · 并发双请求脚本：锁定戳 vs 改势写口争用同一蜂群元数据令牌。

用法：
    .venv/bin/python scripts/race_hp_f05_meta.py

对手先以另一身份占住 colony:1 元数据令牌，随后两路请求并发：
A 路 POST /api/colonies/1/lock，B 路 PATCH /api/colonies/1/strength。
二者必须争用同一令牌；令牌被对手持有时两路均拒写（409），
正式群势值与锁定戳均保持攻击前原状，且败方留痕。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

tmp = tempfile.mkdtemp(prefix="hp05-race-")
os.environ["HIVEPRESS_DB"] = str(Path(tmp) / "race.db")

from fastapi.testclient import TestClient  # noqa: E402

import app as app_mod  # noqa: E402
import backend.identity as identity  # noqa: E402
import backend.store as store  # noqa: E402


def main() -> int:
    app_mod._CONN = None
    identity._TOKENS.clear()
    failures: list[str] = []

    with TestClient(app_mod.app) as client:
        login = client.post(
            "/api/login", json={"login_name": "keeper", "password": "hive-demo"}
        )
        login.raise_for_status()
        auth = {"Authorization": f"Bearer {login.json()['token']}"}

        # 对手身份另册持锁：直连同库写入 holder=rival，模拟并发外部写口
        rival_conn = store.open_db()
        expires = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat()
        rival_conn.execute(
            "INSERT INTO mutex_holders(lock_name, holder, generation, expires_at) "
            "VALUES ('colony:1', 'rival', 1, ?) "
            "ON CONFLICT(lock_name) DO UPDATE SET holder='rival', expires_at=excluded.expires_at",
            (expires,),
        )
        rival_conn.execute(
            "INSERT INTO mutex_traces(lock_name, actor, outcome, created_at) "
            "VALUES ('colony:1','rival','won',?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
        rival_conn.commit()

        before = next(
            c
            for c in client.get("/api/colonies", headers=auth).json()
            if c["id"] == 1
        )

        results: dict[str, tuple[int, str]] = {}

        def hit(name: str, method: str, url: str, payload: dict | None):
            r = client.request(method, url, headers=auth, json=payload)
            results[name] = (r.status_code, r.text)

        threads = [
            threading.Thread(
                target=hit, args=("lock", "POST", "/api/colonies/1/lock", None)
            ),
            threading.Thread(
                target=hit,
                args=("patch", "PATCH", "/api/colonies/1/strength", {"strength_score": 9.9}),
            ),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)

        after = next(
            c
            for c in client.get("/api/colonies", headers=auth).json()
            if c["id"] == 1
        )

        for name in ("lock", "patch"):
            status = results.get(name, (None, "无响应"))[0]
            if status != 409:
                failures.append(
                    f"{name} 期望 409 争用拒绝，实际 {status}：{results.get(name, ('', ''))[1]}"
                )

        if after["strength_score"] != before["strength_score"]:
            failures.append(
                f"正式群势分被改：{before['strength_score']} -> {after['strength_score']}"
            )
        if after["locked"] != before["locked"] or after["locked_at"] != before["locked_at"]:
            failures.append("锁定戳被败方偷改")

        traces = client.get("/api/mutex", headers=auth).json()["traces"]
        lost = [
            t
            for t in traces
            if t["lock_name"] == "colony:1" and t["actor"] == "keeper" and t["outcome"] == "lost"
        ]
        if len(lost) < 2:
            failures.append(f"败方争用痕不足：期望 2 条 keeper lost，实际 {len(lost)}")

        # 清理对手锁
        rival_conn.execute("DELETE FROM mutex_holders WHERE lock_name='colony:1'")
        rival_conn.commit()
        rival_conn.close()

    app_mod._CONN = None
    identity._TOKENS.clear()

    if failures:
        print("RACE FAIL")
        for f in failures:
            print(" -", f)
        return 1
    print("RACE OK · 双请求争用同令牌，败方正式群势值零脏增")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
