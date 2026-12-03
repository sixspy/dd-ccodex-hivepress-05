"""蜂群与继箱。

hivepress-05 口径：锁定戳与正式群势元数据同源，锁定后群势分只读。
群势元数据写口（锁定 / 改势 / 增改继箱）统一争用 `colony:{id}` 令牌，
并在同一数据库事务内做条件更新复核锁定戳；拒写时落可见审计痕。
"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import audit_flow, store
from backend.mutex import acquire, release
from backend.policy import PolicyError

META_TOKEN = "colony:{colony_id}"


def _ensure_readonly(row: dict) -> dict:
    """服务端权威只读标记，页面据此渲染，避免前端自行猜「假绿」。"""
    locked = bool(row.get("locked"))
    row["locked"] = 1 if locked else 0
    row["strength_readonly"] = locked
    row["meta_readonly"] = locked
    row["lock_stamp"] = row.get("locked_at") or ""
    return row


def list_colonies(conn) -> list[dict]:
    return [_ensure_readonly(c) for c in store.fetchall(conn, "SELECT * FROM colonies ORDER BY hive_code")]


def get_colony(conn, colony_id: int) -> dict | None:
    row = store.fetchone(conn, "SELECT * FROM colonies WHERE id=?", (colony_id,))
    return _ensure_readonly(row) if row else None


def create_colony(
    conn,
    *,
    hive_code: str,
    queen_year: int,
    strength_score: float,
    yard_zone: str,
    note: str,
    actor: str,
) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """INSERT INTO colonies(hive_code, queen_year, strength_score, locked, locked_at, yard_zone, note, created_at)
           VALUES (?,?,?,0,'',?,?,?)""",
        (hive_code, queen_year, strength_score, yard_zone, note, now),
    )
    cid = cur.lastrowid
    store.write_journal(conn, actor, "colony.create", f"colony:{cid}", {"hive_code": hive_code})
    conn.commit()
    return get_colony(conn, cid)


def lock_colony(conn, colony_id: int, actor: str) -> dict:
    """写入锁定戳。与改势写口共用 colony 令牌；同事务条件更新防交错。"""
    row = get_colony(conn, colony_id)
    if not row:
        raise LookupError("蜂群不存在")
    if row["locked"]:
        raise PolicyError("群势已锁定")
    token = META_TOKEN.format(colony_id=colony_id)
    acquire(conn, token, actor)
    try:
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "UPDATE colonies SET locked=1, locked_at=? WHERE id=? AND locked=0",
            (now, colony_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            raise PolicyError("群势已锁定")
        store.write_journal(
            conn, actor, "colony.lock", f"colony:{colony_id}", {"locked_at": now}
        )
        conn.commit()
    finally:
        release(conn, token, actor)
    return get_colony(conn, colony_id)


def patch_strength(conn, colony_id: int, strength_score: float, actor: str) -> dict:
    """锁定后群势分只读：同一事务内条件更新，失败零脏增并落拒写痕。『甲』。"""
    row = get_colony(conn, colony_id)
    if not row:
        raise LookupError("蜂群不存在")
    if row["locked"]:
        audit_flow.reject_meta_write(
            conn,
            actor=actor,
            colony_id=colony_id,
            field="strength_score",
            attempted=strength_score,
            reason="锁定后群势分只读",
            locked_at=row["locked_at"],
        )
        conn.commit()
        raise PolicyError("群势已锁定，禁止改分")
    token = META_TOKEN.format(colony_id=colony_id)
    acquire(conn, token, actor)
    try:
        # 同一事务里再按锁定戳复核一次，拦住「先读未锁、后锁已提交」的交错
        cur = conn.execute(
            "UPDATE colonies SET strength_score=? WHERE id=? AND locked=0",
            (strength_score, colony_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            fresh = store.fetchone(
                conn, "SELECT locked_at FROM colonies WHERE id=?", (colony_id,)
            ) or {}
            audit_flow.reject_meta_write(
                conn,
                actor=actor,
                colony_id=colony_id,
                field="strength_score",
                attempted=strength_score,
                reason="锁定后群势分只读（事务复核）",
                locked_at=fresh.get("locked_at") or "",
            )
            conn.commit()
            raise PolicyError("群势已锁定，禁止改分")
        store.write_journal(
            conn, actor, "colony.strength", f"colony:{colony_id}", {"strength_score": strength_score}
        )
        conn.commit()
    finally:
        release(conn, token, actor)
    return get_colony(conn, colony_id)


def list_supers(conn, colony_id: int | None = None) -> list[dict]:
    if colony_id is None:
        return store.fetchall(conn, "SELECT * FROM supers ORDER BY super_code")
    return store.fetchall(
        conn, "SELECT * FROM supers WHERE colony_id=? ORDER BY super_code", (colony_id,)
    )


def add_super(
    conn,
    *,
    colony_id: int,
    super_code: str,
    frame_count: int,
    nectar_est_kg: float,
    actor: str,
) -> dict:
    colony = get_colony(conn, colony_id)
    if not colony:
        raise LookupError("蜂群不存在")
    if colony["locked"]:
        audit_flow.reject_meta_write(
            conn,
            actor=actor,
            colony_id=colony_id,
            field="super.add",
            attempted=super_code,
            reason="锁定后禁改继箱组成",
            locked_at=colony["locked_at"],
        )
        conn.commit()
        raise PolicyError("群势已锁定，禁止增改继箱")
    token = META_TOKEN.format(colony_id=colony_id)
    acquire(conn, token, actor)
    try:
        fresh = store.fetchone(conn, "SELECT locked FROM colonies WHERE id=?", (colony_id,))
        if fresh and fresh["locked"]:
            conn.rollback()
            raise PolicyError("群势已锁定，禁止增改继箱")
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            """INSERT INTO supers(colony_id, super_code, frame_count, nectar_est_kg, status, updated_at)
               VALUES (?,?,?,?, '在箱', ?)""",
            (colony_id, super_code, frame_count, nectar_est_kg, now),
        )
        sid = cur.lastrowid
        store.write_journal(conn, actor, "super.add", f"super:{sid}", {"super_code": super_code})
        conn.commit()
    finally:
        release(conn, token, actor)
    return store.fetchone(conn, "SELECT * FROM supers WHERE id=?", (sid,))


def yard_board(conn) -> dict:
    colonies = list_colonies(conn)
    locked = sum(1 for c in colonies if c["locked"])
    supers = list_supers(conn)
    nectar = sum(float(s["nectar_est_kg"]) for s in supers)
    return {
        "colony_count": len(colonies),
        "locked_count": locked,
        "super_count": len(supers),
        "nectar_est_kg": round(nectar, 2),
    }
