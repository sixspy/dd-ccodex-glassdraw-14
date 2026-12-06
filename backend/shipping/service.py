from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend.audit.service import close_open_entries, record_tally_entry
from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection
from backend.stubs.registry import run_cut_checks

def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def list_lots(status: str | None = None) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        sql = """
        SELECT l.*, s.slot_code, r.run_code
        FROM ship_lots l
        LEFT JOIN kiln_slots s ON s.id = l.slot_id
        LEFT JOIN furnace_runs r ON r.id = l.run_id
        """
        if status:
            rows = fetch_all(conn, sql + " WHERE l.ship_status = ? ORDER BY l.id DESC", (status,))
        else:
            rows = fetch_all(conn, sql + " ORDER BY l.id DESC LIMIT 200")
    finally:
        conn.close()
    # 对齐灯只许由库里两列的真实关系计算，页面不得自行判平。
    for row in rows:
        in_count = int(row["in_tube_count"])
        out_count = row["out_tube_count"]
        row["count_delta"] = None if out_count is None else in_count - int(out_count)
        row["aligned"] = out_count is not None and int(out_count) == in_count
    return rows


def list_slots() -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return fetch_all(conn, "SELECT * FROM kiln_slots ORDER BY slot_code")
    finally:
        conn.close()


def occupy_slot(slot_id: int, delta: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        row = fetch_one(conn, "SELECT * FROM kiln_slots WHERE id = ?", (slot_id,))
        if not row:
            return {"ok": False, "reason": "窑位不存在"}
        new_count = int(row["occupied_count"]) + delta
        if new_count < 0 or new_count > int(row["capacity_tubes"]):
            return {"ok": False, "reason": "占用超出容量"}
        conn.execute("UPDATE kiln_slots SET occupied_count = ? WHERE id = ?", (new_count, slot_id))
        conn.commit()
        return {"ok": True, "occupied_count": new_count}
    finally:
        conn.close()


def create_ship_lot(payload: dict[str, Any]) -> dict[str, Any]:
    conn = get_connection()
    try:
        code = payload.get("lot_code") or _next_lot_code(conn)
        conn.execute(
            "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
            " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                code,
                payload.get("run_id"),
                payload.get("slot_id"),
                int(payload["in_tube_count"]),
                payload.get("out_tube_count"),
                0,
                0,
                int(payload.get("trial_batch", 0)),
                payload.get("retail_tag", "hold"),
                "in_kiln",
                _utc_now(),
            ),
        )
        conn.commit()
        return {"ok": True, "lot": fetch_one(conn, "SELECT * FROM ship_lots WHERE lot_code = ?", (code,))}
    finally:
        conn.close()


def align_out_count(lot_id: int, out_count: int) -> dict[str, Any]:
    """入窑支数与出窑支数同笔对齐（切口 14 主链路）。

    甲写法：读取、差额判定、正式计数写入、编年留痕全部收进同一个数据库
    写事务（BEGIN IMMEDIATE 立即取写锁，消灭两连接间的 TOCTOU 窗口）。
      - 差额存在：守卫 UPDATE 零行命中，正式计数零改，只落影子对齐条，回滚
        正式计数路径后提交编年；
      - 两边相等：守卫 UPDATE 命中一行，原子升正正式计数，同事务闭合旧影子条
        并写升正编年。
    全系统只有这一种对齐落库口径，不会出现计数已改平而影子条仍挂差额。
    """
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        lot = fetch_one(conn, "SELECT * FROM ship_lots WHERE id = ?", (lot_id,))
        if not lot:
            conn.rollback()
            return {"ok": False, "reason": "批次不存在"}
        in_count = int(lot["in_tube_count"])
        ctx = {"count_mismatch": 1 if in_count != out_count else 0}
        cuts = run_cut_checks("ship_lot", {**ctx, "wrong_ship_flag": lot.get("wrong_ship_flag", 0)})
        if any(c.get("block") for c in cuts if c.get("cut") == "入窑支数与出窑支数须同笔对齐"):
            # 差额：正式计数零改，只写影子对齐条留痕，差额十二支不许被吃掉。
            entry = record_tally_entry(conn, lot_id, in_count, out_count, promoted=False)
            conn.commit()
            return {
                "ok": False,
                "reason": "入窑支数与出窑支数须同笔对齐",
                "cuts": cuts,
                "count_delta": in_count - out_count,
                "audit_entry": entry,
            }
        # 守卫 UPDATE：WHERE 内再次要求两列相等，锁内复核，并发差额笔只能零行命中。
        cur = conn.execute(
            "UPDATE ship_lots SET out_tube_count = ?, updated_at = ?"
            " WHERE id = ? AND in_tube_count = ?",
            (out_count, _utc_now(), lot_id, out_count),
        )
        if cur.rowcount != 1:
            # 锁内复核发现差额（典型并发交错）：正式计数事务整体回滚、零改，
            # 回滚后用独立事务只补影子编年，绝不让差额十二支无声消失。
            conn.rollback()
            conn.close()
            shadow_conn = get_connection()
            try:
                entry = record_tally_entry(shadow_conn, lot_id, in_count, out_count, promoted=False)
                shadow_conn.commit()
            finally:
                shadow_conn.close()
            return {
                "ok": False,
                "reason": "入窑支数与出窑支数须同笔对齐",
                "count_delta": in_count - out_count,
                "audit_entry": entry,
            }
        closed_shadow = close_open_entries(conn, lot_id)
        entry = record_tally_entry(conn, lot_id, in_count, out_count, promoted=True)
        conn.commit()
        refreshed = _get_lot(lot_id)
        return {"ok": True, "lot": refreshed, "audit_entry": entry, "closed_shadow_entries": closed_shadow}
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            conn.close()
        except sqlite3.ProgrammingError:  # 守卫失败分支已提前关闭
            pass


def apply_pass_stamp(lot_id: int, stress_mpa: float, stamper_id: int) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    gauge_pending = fetch_one(
        get_connection(),
        "SELECT COUNT(*) AS c FROM wall_gauges WHERE sample_returned = 0",
    )
    ctx = {
        "sample_returned": 0 if gauge_pending and gauge_pending["c"] else 1,
        "stress_checked": lot.get("stress_checked", 0),
        "stamp_applied": lot.get("stamp_applied", 0),
    }
    cuts = run_cut_checks("ship_stamp", ctx)
    blocking = [c for c in cuts if c.get("block")]
    if blocking:
        return {"ok": False, "cuts": blocking}
    if not lot.get("stress_checked"):
        return {"ok": False, "reason": "出窑缺应力快测联检"}
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at, stamper_id)"
            " VALUES (?,?,?,?,?)",
            (lot_id, stress_mpa, 0, _utc_now(), stamper_id),
        )
        conn.execute(
            "UPDATE ship_lots SET stamp_applied = 1, ship_status = 'stamped', updated_at = ? WHERE id = ?",
            (_utc_now(), lot_id),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def record_stress_check(lot_id: int, stress_mpa: float) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    if not lot.get("stamp_applied") and stress_mpa > 0:
        cuts = run_cut_checks("ship_stamp", {"stamp_applied": 0})
        if any(c.get("block") for c in cuts):
            return {"ok": False, "reason": "合格章未盖前应力栏禁预填"}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET stress_checked = 1, updated_at = ? WHERE id = ?",
            (_utc_now(), lot_id),
        )
        existing = fetch_one(conn, "SELECT id FROM stress_stamps WHERE lot_id = ?", (lot_id,))
        if existing:
            conn.execute(
                "UPDATE stress_stamps SET stress_mpa = ?, prefill_blocked = ? WHERE lot_id = ?",
                (stress_mpa, 0 if lot.get("stamp_applied") else 1, lot_id),
            )
        else:
            conn.execute(
                "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at)"
                " VALUES (?,?,?,?)",
                (lot_id, stress_mpa, 0 if lot.get("stamp_applied") else 1, _utc_now()),
            )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def wrong_ship_disposition(lot_id: int, mode: str) -> dict[str, Any]:
    if mode not in ("return_truck", "shadow_hold"):
        return {"ok": False, "reason": "须整车退回或影子扣留择一"}
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET wrong_ship_flag = 1, disposition = ?, ship_status = ?, updated_at = ?"
            " WHERE id = ?",
            (mode, "returned" if mode == "return_truck" else "shadow", _utc_now(), lot_id),
        )
        if mode == "shadow_hold":
            conn.execute(
                "INSERT INTO shadow_holds (lot_id, hold_reason, qty_tubes, active, created_at)"
                " VALUES (?,?,?,?,?)",
                (lot_id, "错发管影子扣留", lot.get("out_tube_count") or lot["in_tube_count"], 1, _utc_now()),
            )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def set_retail_tag(lot_id: int, tag: str) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    trial = int(lot.get("trial_batch", 0))
    if trial and tag == "retail":
        cuts = run_cut_checks("ship_lot", {"trial_retail_mismatch": 1})
        if any(c.get("block") for c in cuts):
            return {"ok": False, "reason": "试拉批次被库页标成量产可售"}
    conn = get_connection()
    try:
        conn.execute("UPDATE ship_lots SET retail_tag = ?, updated_at = ? WHERE id = ?", (tag, _utc_now(), lot_id))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def shipping_dashboard() -> dict[str, Any]:
    conn = get_connection()
    try:
        stamped = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE stamp_applied = 1")
        in_kiln = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE ship_status = 'in_kiln'")
        slots = fetch_all(conn, "SELECT slot_code, occupied_count, capacity_tubes FROM kiln_slots")
        # 差额口径：出窑列缺失或两列不等即为未对齐；未对齐支数按在窑差额求和，
        # 未出窑的批次按入窑全数计入（仍在窑位上，一支都不能被悄悄抹平）。
        misaligned = fetch_one(
            conn,
            "SELECT COUNT(*) AS c FROM ship_lots"
            " WHERE out_tube_count IS NULL OR out_tube_count <> in_tube_count",
        )
        open_delta = fetch_one(
            conn,
            "SELECT COALESCE(SUM(in_tube_count - COALESCE(out_tube_count, 0)), 0) AS d FROM ship_lots"
            " WHERE out_tube_count IS NULL OR out_tube_count <> in_tube_count",
        )
        return {
            "stamped_lots": stamped["c"] if stamped else 0,
            "in_kiln_lots": in_kiln["c"] if in_kiln else 0,
            "slots": slots,
            "misaligned_lots": misaligned["c"] if misaligned else 0,
            "open_count_delta_tubes": open_delta["d"] if open_delta else 0,
        }
    finally:
        conn.close()


def _get_lot(lot_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        return fetch_one(conn, "SELECT * FROM ship_lots WHERE id = ?", (lot_id,))
    finally:
        conn.close()


def _next_lot_code(conn) -> str:
    cur = conn.execute("SELECT COUNT(*) AS c FROM ship_lots")
    n = int(cur.fetchone()["c"]) + 1
    return f"LOT-{datetime.now().strftime('%Y%m%d')}-{n:04d}"