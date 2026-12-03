"""hivepress-05 · 失败测乙：蜂场群势页把已锁映成可改假绿。

假绿的定义：页面只凭客户端身位掩藏改分按钮，服务端却不给权威只读标记，
锁定戳与群势元数据也没有同源暴露。修复必须由服务端契约驱动页面，
不能只给按钮置灰。
"""
from __future__ import annotations


def _by_code(rows: list[dict], code: str) -> dict:
    return next(c for c in rows if c["hive_code"] == code)


def test_locked_colony_exposes_server_side_readonly_contract(client, auth):
    rows = client.get("/api/colonies", headers=auth).json()
    locked = _by_code(rows, "H-东-02")
    unlocked = _by_code(rows, "H-东-01")

    # 服务端权威只读标记，而不是前端自己猜
    assert locked["strength_readonly"] is True
    assert locked["meta_readonly"] is True
    assert locked["locked_at"], "锁定戳必须随群势元数据一起暴露"
    assert unlocked["strength_readonly"] is False

    # 新锁定也要立刻带戳，锁定戳与正式群势同源
    locked_resp = client.post("/api/colonies/1/lock", headers=auth)
    assert locked_resp.status_code == 200
    assert locked_resp.json()["locked_at"]

    rows2 = client.get("/api/colonies", headers=auth).json()
    c1 = _by_code(rows2, "H-东-01")
    assert c1["locked"] == 1
    assert c1["strength_readonly"] is True
    assert c1["lock_stamp"] == c1["locked_at"]


def test_yard_page_consumes_readonly_flag_and_audit_page_lists_rejects(client, auth):
    page = client.get("/yard.html")
    assert page.status_code == 200
    # 页面必须以服务端只读标记为准（不是旧的 c.locked 三元假绿）
    assert "strength_readonly" in page.text
    assert "只读" in page.text
    assert 'c.locked ? ""' not in page.text

    audit_page = client.get("/audit.html")
    assert audit_page.status_code == 200, "需要可翻看的操作审计页"

    # 制造一次锁定后改势拒写，审计页应能查到拒写痕
    client.patch(
        "/api/colonies/2/strength",
        headers=auth,
        json={"strength_score": 9.9},
    )
    audit = client.get("/api/audit?only_reject=1", headers=auth).json()
    assert any(
        row["verb"] == "colony.meta.reject" and row["subject"] == "colony:2"
        for row in audit
    )
