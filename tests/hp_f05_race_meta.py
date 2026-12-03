"""hivepress-05 · 争用失败测：锁定与改势共用令牌，败方零脏增。

锁定戳与改势写口必须争用同一把蜂群元数据令牌。
令牌被占时，败方正式群势值必须与攻击前一致，且留败方痕迹。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from backend import colony_flow, mutex, store


def test_lock_and_strength_write_share_meta_token(tmp_path):
    db_path = tmp_path / "hp05_race.db"
    conn_ref = store.bootstrap(db_path)
    conn_patch = store.bootstrap(db_path)
    conn_lock = store.bootstrap(db_path)

    before = colony_flow.get_colony(conn_patch, 1)
    original = float(before["strength_score"])
    assert before["locked"] == 0

    token = "colony:1"
    mutex.acquire(conn_ref, token, "rival")

    # 改势写口遇到令牌被占：拒写，正式值不动
    with pytest.raises(HTTPException) as patch_err:
        colony_flow.patch_strength(conn_patch, 1, 5.5, "keeper")
    assert patch_err.value.status_code == 409

    # 锁定写口争用同一令牌：同样落败，不得偷写锁定戳
    with pytest.raises(HTTPException) as lock_err:
        colony_flow.lock_colony(conn_lock, 1, "keeper")
    assert lock_err.value.status_code == 409

    final = colony_flow.get_colony(conn_patch, 1)
    assert final["strength_score"] == pytest.approx(original)
    assert final["locked"] == 0
    assert final["locked_at"] == ""

    # 败方必须留痕，且同轮持锁人胜出记录存在
    state = mutex.list_state(conn_ref)
    assert any(
        t["lock_name"] == token and t["actor"] == "keeper" and t["outcome"] == "lost"
        for t in state["traces"]
    )
    assert any(
        t["lock_name"] == token and t["actor"] == "rival" and t["outcome"] == "won"
        for t in state["traces"]
    )
