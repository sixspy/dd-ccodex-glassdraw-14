"""glassdraw-14 争用红测 —— 两笔对齐请求同时提交时是否都把计数改平。

两层并发验证：
  1. 确定性屏障测试（本文件）：旁路切口桩的预先拦截，专测服务自身的事务原子性。
     用 threading.Barrier 在两个连接都抵达 UPDATE ship_lots 处汇合，制造确定性
     TOCTOU 交错：一笔 108（与入窑 120 不等）、一笔 120（相等）。坏实现会两笔
     都写成功、计数被改成 108；正确实现把校验与写入收进同一写事务，差额笔
     零行命中、正式计数零改。
  2. 端到端双 HTTP 请求场景见 tests/race_gd_f14_tally.py。
"""
from __future__ import annotations

import threading

import pytest

from f14_support import fetch_lot, make_lot


def _run_concurrent_align(f14_db, lot_id: int, monkeypatch):
    import backend.db.connection as conn_mod
    from backend.shipping import service as ship_svc

    # 旁路切口桩：假设两笔请求都通过了前置校验，只考验「同笔事务」本身。
    # service 以 from-import 直接绑定了函数名，补丁必须打在服务模块上。
    monkeypatch.setattr(ship_svc, "run_cut_checks", lambda scene, ctx: [])

    barrier = threading.Barrier(2, timeout=2)
    # service 以 from-import 在导入期绑定了 get_connection，补丁必须打在服务本地名上。
    original_get = ship_svc.get_connection

    class BarrierConnection:
        """代理真实连接（保留 row_factory/PRAGMA），仅在 UPDATE ship_lots 前设屏障。"""

        def __init__(self, real):
            object.__setattr__(self, "_real", real)

        def execute(self, sql, params=()):
            if str(sql).lstrip().upper().startswith("UPDATE SHIP_LOTS"):
                try:
                    barrier.wait(timeout=2)
                except threading.BrokenBarrierError:  # 写锁串行化时只可能单方抵达
                    pass
            return self._real.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._real, name)

    monkeypatch.setattr(ship_svc, "get_connection", lambda: BarrierConnection(original_get()))

    results: dict[str, object] = {}

    def call(name: str, out_count: int) -> None:
        try:
            results[name] = ship_svc.align_out_count(lot_id, out_count)
        except Exception as exc:  # pragma: no cover - 仅用于暴露死锁/报错
            results[name] = {"ok": False, "reason": repr(exc)}

    t_bad = threading.Thread(target=call, args=("bad", 108))
    t_good = threading.Thread(target=call, args=("good", 120))
    t_bad.start()
    t_good.start()
    t_bad.join(timeout=15)
    t_good.join(timeout=15)
    assert not t_bad.is_alive() and not t_good.is_alive(), "并发两笔都必须返回，不允许挂死"
    return results


def test_concurrent_align_cannot_both_flatten_counts(f14_db, monkeypatch):
    lot_id = make_lot(None, None, in_tube_count=120)

    results = _run_concurrent_align(f14_db, lot_id, monkeypatch)
    assert set(results) == {"bad", "good"}

    oks = [name for name, res in results.items() if isinstance(res, dict) and res.get("ok")]
    assert len(oks) <= 1, "两笔并发对齐不得同时成功改平计数"

    lot = fetch_lot(lot_id)
    assert lot["in_tube_count"] == 120
    assert lot["out_tube_count"] in (None, 120), (
        f"差额笔 108 不得落库，实际 out={lot['out_tube_count']}（差额被并发悄悄抹平）"
    )

    from backend.audit import service as audit_svc

    if lot["out_tube_count"] == 120:
        assert audit_svc.list_open_tally_entries(lot_id) == [], (
            "正式计数已对齐时不得残留开放影子差额条（禁混用）"
        )
    trail = audit_svc.list_tally_entries(lot_id)
    assert any(int(e["delta_tubes"]) == 12 for e in trail), "并发差额笔十二支仍须在编年留痕"
