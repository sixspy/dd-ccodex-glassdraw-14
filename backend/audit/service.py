"""编年审计服务 —— 入窑支数与出窑支数对齐留痕。

口径（与出窑合格服务共用一种对齐落库，禁止混用）：
  - 两边相等、正式计数被原子升正：promoted=1，编年条目随事务闭合（closed=1）；
  - 两边不等、正式计数零改：只写影子对齐条（promoted=0, closed=0），
    差额说明必须落字，差额绝不允许被对齐动作悄悄抹平；
  - 同批次后来补齐对齐时，先前开放的影子条在同一事务内闭合，
    杜绝「正式计数已改平而影子条仍挂差额」的混用状态。
"""
from __future__ import annotations

from typing import Any

from backend.db.connection import UTC_FMT, fetch_all
from datetime import datetime, timezone


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def record_tally_entry(
    conn,
    lot_id: int,
    in_tube_count: int,
    requested_out_tube_count: int,
    promoted: bool,
) -> dict[str, Any]:
    """在调用方给定的连接/事务内写一条编年（影子或升正）。

    必须与正式计数写入共用同一连接同一事务，保证同笔对齐、同生共死。
    """
    delta = int(in_tube_count) - int(requested_out_tube_count)
    if promoted:
        note = "入窑与出窑支数相等，正式计数原子升正"
        closed = 1
    else:
        note = f"入窑{int(in_tube_count)}支、出窑申报{int(requested_out_tube_count)}支，差额{delta}支未对齐，正式计数零改"
        closed = 0
    cur = conn.execute(
        "INSERT INTO tally_align_audits (lot_id, in_tube_count, requested_out_tube_count,"
        " delta_tubes, promoted, closed, note, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (
            lot_id,
            int(in_tube_count),
            int(requested_out_tube_count),
            delta,
            1 if promoted else 0,
            closed,
            note,
            _utc_now(),
        ),
    )
    row = conn.execute("SELECT * FROM tally_align_audits WHERE id = last_insert_rowid()").fetchone()
    return dict(row) if row else {"id": cur.lastrowid}


def close_open_entries(conn, lot_id: int) -> int:
    """同事务内闭合该批次所有开放影子条，返回闭合条数。"""
    cur = conn.execute(
        "UPDATE tally_align_audits SET closed = 1 WHERE lot_id = ? AND closed = 0",
        (lot_id,),
    )
    return cur.rowcount


def list_tally_entries(lot_id: int) -> list[dict[str, Any]]:
    from backend.db.connection import get_connection

    conn = get_connection()
    try:
        return fetch_all(
            conn,
            "SELECT * FROM tally_align_audits WHERE lot_id = ? ORDER BY id",
            (lot_id,),
        )
    finally:
        conn.close()


def list_open_tally_entries(lot_id: int) -> list[dict[str, Any]]:
    """仍未闭合的影子对齐条：差额尚未被正式计数消化的留痕。"""
    from backend.db.connection import get_connection

    conn = get_connection()
    try:
        return fetch_all(
            conn,
            "SELECT * FROM tally_align_audits WHERE lot_id = ? AND closed = 0 ORDER BY id",
            (lot_id,),
        )
    finally:
        conn.close()
