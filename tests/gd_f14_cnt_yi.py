"""glassdraw-14 红测乙 —— 出窑合格页上的对齐灯、总览看板的差额（乙写法口径）。

页面不得把不等的两边画成已对齐。后端是页面唯一数据源，因此这里锁定
出窑批次与总览接口必须给出诚实的对齐字段，前端对齐灯只许按该字段渲染。
"""
from __future__ import annotations

import pytest

from f14_support import make_lot

pytestmark = pytest.mark.usefixtures("f14_db")


def test_lot_payload_exposes_honest_alignment_flag(client, auth_headers):
    """120/108 夹具下，批次接口的 aligned 必须为 False，并带差额字段。"""
    lot_id = make_lot(client, auth_headers, in_tube_count=120, out_tube_count=108)

    r = client.get("/api/v1/shipping/lots", headers=auth_headers)
    assert r.status_code == 200
    target = next(item for item in r.json()["items"] if item["id"] == lot_id)

    assert target["in_tube_count"] == 120
    assert target["out_tube_count"] == 108
    assert target["aligned"] is False, "两边不等时对齐灯不得亮"
    assert int(target["count_delta"]) == 12, "页面必须能显示差额十二支"


def test_aligned_flag_true_only_when_counts_equal(client, auth_headers):
    """两边相等时 aligned 才为 True、差额为 0。"""
    lot_id = make_lot(client, auth_headers, in_tube_count=120, out_tube_count=120)

    r = client.get("/api/v1/shipping/lots", headers=auth_headers)
    target = next(item for item in r.json()["items"] if item["id"] == lot_id)

    assert target["aligned"] is True
    assert int(target["count_delta"]) == 0


def test_rejected_align_request_does_not_light_the_lamp(client, auth_headers):
    """对 120 的批次提交 108 被拒后，重新拉取页面仍显示未对齐。"""
    lot_id = make_lot(client, auth_headers, in_tube_count=120)

    r = client.post(
        f"/api/v1/shipping/lots/{lot_id}/out-count",
        headers=auth_headers,
        json={"out_tube_count": 108},
    )
    assert r.status_code == 400

    r = client.get("/api/v1/shipping/lots", headers=auth_headers)
    target = next(item for item in r.json()["items"] if item["id"] == lot_id)
    assert target["aligned"] is False
    assert target["out_tube_count"] is None


def test_dashboard_reports_misaligned_lots_and_delta(client, auth_headers):
    """总览看板必须暴露差额批数与未对齐支数，禁止只报一团和气的汇总。"""
    before = client.get("/api/v1/shipping/stats", headers=auth_headers).json()
    base_mis = int(before["misaligned_lots"])
    base_delta = int(before["open_count_delta_tubes"])

    make_lot(client, auth_headers, in_tube_count=120, out_tube_count=108)  # 差额 12
    make_lot(client, auth_headers, in_tube_count=60, out_tube_count=60)    # 已对齐

    r = client.get("/api/v1/shipping/stats", headers=auth_headers)
    assert r.status_code == 200
    stats = r.json()

    assert int(stats["misaligned_lots"]) == base_mis + 1, "新增一个差额批，未对齐批数只增一"
    assert int(stats["open_count_delta_tubes"]) == base_delta + 12, "差额十二支必须体现在看板"
    # 已对齐批次不得计入差额。
    assert int(stats["open_count_delta_tubes"]) < base_delta + 120


def test_shipping_view_renders_lamp_from_backend_flag():
    """出窑页源码：对齐灯只许依据后端 aligned 字段，禁止前端自行判平。"""
    view = (
        __import__("pathlib")
        .Path(__file__)
        .resolve()
        .parent.parent.joinpath("frontend", "js", "views", "shipping.js")
        .read_text(encoding="utf-8")
    )
    assert "aligned" in view, "出窑合格页必须渲染对齐灯字段 aligned"
    # 禁止前端把「点过对齐按钮」直接当成功：成功提示只能在接口成功后出现。
    assert "out_tube_count === l.in_tube_count" not in view.replace(" ", ""), (
        "对齐灯不得由前端自行比较两列后点亮，须以后端 aligned 为准"
    )
