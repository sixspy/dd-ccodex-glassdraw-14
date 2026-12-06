"""glassdraw-14 红测甲 —— 出窑合格服务里的支数写入（甲写法：同笔事务，差额回滚）。

主链路：入窑支数与出窑支数须同笔对齐。
夹具：入窑 120、出窑 108，差额 12。
要求：
  1. 差额存在时 align_out_count 不得改写正式计数（零改），返回 ok=False；
  2. 差额 12 必须在编年审计里留痕，不能被悄悄抹平；
  3. 两边相等时才原子落库，正式计数更新且不留差额影子；
  4. 不得出现「正式计数已改平、影子/编年里仍挂差额」的混用状态。
"""
from __future__ import annotations

import pytest

from f14_support import fetch_lot, make_lot

pytestmark = pytest.mark.usefixtures("f14_db")


def test_mismatch_keeps_official_counts_untouched():
    """120 对 108：正式计数零改，差额 12 仍在。"""
    from backend.shipping import service as ship_svc

    lot_id = make_lot(None, None, in_tube_count=120)

    result = ship_svc.align_out_count(lot_id, 108)

    assert result["ok"] is False, "差额存在时对齐必须拒绝，不能返回成功"
    lot = fetch_lot(lot_id)
    assert lot["in_tube_count"] == 120
    assert lot["out_tube_count"] is None, "出窑正式计数必须保持原样，不得被写成 108"


def test_mismatch_leaves_chronicle_audit_trail():
    """差额 12 必须写进编年审计服务，差额说明不得为空。"""
    from backend.audit import service as audit_svc
    from backend.shipping import service as ship_svc

    lot_id = make_lot(None, None, in_tube_count=120)

    ship_svc.align_out_count(lot_id, 108)

    entries = audit_svc.list_tally_entries(lot_id)
    assert len(entries) == 1, "差额对齐请求必须在编年留下且仅留一条审计"
    entry = entries[0]
    assert int(entry["in_tube_count"]) == 120
    assert int(entry["requested_out_tube_count"]) == 108
    assert int(entry["delta_tubes"]) == 12, "编年必须记明差额十二支"
    assert int(entry["promoted"]) == 0, "差额请求只能记为未升正，不得污染正式计数"
    assert entry["note"], "编年不得没有差额说明"


def test_equal_counts_promote_official_count_without_shadow():
    """120 对 120：原子升正计数，且不产生影子差额条。"""
    from backend.audit import service as audit_svc
    from backend.shipping import service as ship_svc

    lot_id = make_lot(None, None, in_tube_count=120)

    result = ship_svc.align_out_count(lot_id, 120)

    assert result["ok"] is True
    lot = fetch_lot(lot_id)
    assert lot["in_tube_count"] == 120
    assert lot["out_tube_count"] == 120
    pending = audit_svc.list_open_tally_entries(lot_id)
    assert pending == [], "两边对齐后不得残留未升正的影子差额条"


def test_no_mixed_state_official_flat_but_shadow_keeps_delta():
    """禁混用：不能计数已改平而影子条里还留着差额。"""
    from backend.audit import service as audit_svc
    from backend.shipping import service as ship_svc

    lot_id = make_lot(None, None, in_tube_count=120)

    ship_svc.align_out_count(lot_id, 108)  # 差额请求：应被拒
    ship_svc.align_out_count(lot_id, 120)  # 随后补齐：应升正

    lot = fetch_lot(lot_id)
    assert lot["out_tube_count"] == 120, "补齐后正式计数为 120"
    open_entries = audit_svc.list_open_tally_entries(lot_id)
    assert open_entries == [], "正式计数已对齐时，影子差额条必须全部闭合，禁止混用"
    trail = audit_svc.list_tally_entries(lot_id)
    assert any(int(e["delta_tubes"]) == 12 and int(e["promoted"]) == 0 for e in trail), (
        "被拒的那笔差额十二支仍须在编年可查"
    )
