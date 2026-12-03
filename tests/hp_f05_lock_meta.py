"""hivepress-05 · 失败测甲：锁定后仍改写正式群势分。

口径选甲：锁定校验与正式群势元数据更新必须在同一数据库事务内拦截；
失败时正式群势字段保持原状（零脏增），并落可见拒写痕。
"""
from __future__ import annotations

import threading

import pytest

from backend import colony_flow, store
from backend.policy import PolicyError


@pytest.fixture()
def locked_strength_attack(client, auth):
    """夹具「已锁定蜂群仍改群势分」：对已锁的 H-东-02 发起改势攻击。"""
    before_rows = client.get("/api/colonies", headers=auth).json()
    before = next(c for c in before_rows if c["hive_code"] == "H-东-02")
    assert before["locked"] == 1, "夹具要求目标蜂群已锁定"

    response = client.patch(
        "/api/colonies/2/strength",
        headers=auth,
        json={"strength_score": 9.9},
    )
    after_rows = client.get("/api/colonies", headers=auth).json()
    after = next(c for c in after_rows if c["id"] == 2)
    return {"before": before, "response": response, "after": after}


def test_locked_colony_strength_stays_readonly_and_audited(
    client, auth, locked_strength_attack
):
    attack = locked_strength_attack
    # 锁定后改势必须拒写
    assert attack["response"].status_code == 400
    # 正式群势分零脏增
    assert attack["after"]["strength_score"] == pytest.approx(
        attack["before"]["strength_score"]
    )
    assert attack["after"]["locked"] == 1
    # 锁定戳与群势元数据不得错位
    assert attack["after"]["locked_at"] == attack["before"]["locked_at"]
    assert attack["after"]["locked_at"]

    # 改口须可见拒写痕（审计流水可查，不依赖前端置灰）
    journal = client.get("/api/journal?limit=50", headers=auth).json()
    rejects = [
        j
        for j in journal
        if j["verb"] == "colony.meta.reject" and j["subject"] == "colony:2"
    ]
    assert rejects, "锁定后改势必须在审计服务留下拒写痕"
    assert "strength" in rejects[0]["payload"]
    assert "9.9" in rejects[0]["payload"]


def test_interleaved_lock_never_leaves_locked_dirty_strength(tmp_path, monkeypatch):
    """锁定戳提交后，改势事务不得再写正式群势分。

    用事件闸门复现事故：改势侧先读到「未锁」旧行并停在写口前，另一连接随后
    提交锁定戳，改势侧才继续写。正确实现必须在同一事务里用条件更新再拦一次，
    正式值保持原状，且拒写可见。
    """
    db_path = tmp_path / "hp05_toctou.db"
    conn_patch = store.bootstrap(db_path)
    conn_lock = store.bootstrap(db_path)

    before = colony_flow.get_colony(conn_patch, 3)
    original = float(before["strength_score"])
    assert before["locked"] == 0

    real_get = colony_flow.get_colony
    read_done = threading.Event()
    lock_done = threading.Event()

    def gated_get(conn, colony_id):
        row = real_get(conn, colony_id)
        if threading.current_thread().name == "hp05-patcher":
            read_done.set()
            lock_done.wait(5)
        return row

    monkeypatch.setattr(colony_flow, "get_colony", gated_get)
    errors: list[BaseException] = []

    def patch_worker():
        try:
            colony_flow.patch_strength(conn_patch, 3, 1.0, "patcher")
        except BaseException as exc:  # noqa: BLE001 - 测的就是拒写异常
            errors.append(exc)

    worker = threading.Thread(target=patch_worker, name="hp05-patcher")
    worker.start()
    assert read_done.wait(5), "改势侧未到达旧行读取点"
    # 另一连接抢先提交锁定戳（模拟锁定戳与改势读交错提交）
    conn_lock.execute(
        "UPDATE colonies SET locked=1, locked_at='2026-12-03T00:00:00+00:00' WHERE id=3"
    )
    conn_lock.execute(
        "INSERT INTO event_journal(actor, verb, subject, payload, created_at) "
        "VALUES ('keeper','colony.lock','colony:3','{}','2026-12-03T00:00:00+00:00')"
    )
    conn_lock.commit()
    lock_done.set()
    worker.join(5)

    final = real_get(conn_patch, 3)
    assert final["locked"] == 1
    # 锁定提交后，正式群势分必须仍是攻击前的值
    assert final["strength_score"] == pytest.approx(original)
    assert final["locked_at"] == "2026-12-03T00:00:00+00:00"
    assert errors, "锁定后继续改势必须被同一事务拦截"
    assert isinstance(errors[0], PolicyError)

    # 拒写痕须落在审计里
    rejects = store.fetchall(
        conn_patch,
        "SELECT * FROM event_journal WHERE verb='colony.meta.reject' AND subject='colony:3'",
    )
    assert rejects
