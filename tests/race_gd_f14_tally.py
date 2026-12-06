"""glassdraw-14 端到端争用场景：并发双请求同时提交对齐。

直接执行： .venv/bin/python -m tests.race_gd_f14_tally
（文件名不匹配 pytest 默认 test_*.py 规则，不会被普通 pytest 收集；
 确定性屏障版在 tests/gd_f14_tally_race.py 内。）

场景：同一批次入窑 120，两个请求几乎同时 POST /lots/{id}/out-count，
一笔报 108、一笔报 120。断言无论谁先谁后：
  - 108 那笔绝不能把正式计数改平；
  - 库里最终两列要么仍未出窑，要么严格相等（120/120）；
  - 差额 12 在编年审计可查；正式对齐时无开放影子条（禁混用）。
"""
from __future__ import annotations

import threading
from pathlib import Path

from f14_support import _TMP_DIR, fetch_lot, make_lot  # noqa: E402


def run_scenario() -> dict[str, object]:
    import os

    db_path = _TMP_DIR / "race_http_case.db"
    if db_path.exists():
        db_path.unlink()
    os.environ["GLASSDRAW_DB"] = str(db_path)

    from backend import config
    from backend.db import connection as conn_mod

    config.DB_PATH = str(db_path)
    conn_mod.DB_PATH = str(db_path)
    conn_mod.init_database(force_seed=True)

    from fastapi.testclient import TestClient

    from backend.main import app

    client = TestClient(app)
    token = client.post(
        "/api/v1/auth/login", json={"username": "op01", "password": "op01"}
    ).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    lot_id = make_lot(client, headers, in_tube_count=120)

    barrier = threading.Barrier(2, timeout=10)
    outcomes: dict[str, object] = {}

    def post_align(name: str, out_count: int) -> None:
        barrier.wait()
        r = client.post(
            f"/api/v1/shipping/lots/{lot_id}/out-count",
            headers=headers,
            json={"out_tube_count": out_count},
        )
        outcomes[name] = {"status": r.status_code, "body": r.json()}

    t_bad = threading.Thread(target=post_align, args=("bad_108", 108))
    t_good = threading.Thread(target=post_align, args=("good_120", 120))
    t_bad.start()
    t_good.start()
    t_bad.join()
    t_good.join()

    lot = fetch_lot(lot_id)
    from backend.audit import service as audit_svc

    return {
        "outcomes": outcomes,
        "lot": lot,
        "audit_trail": audit_svc.list_tally_entries(lot_id),
        "open_shadow": audit_svc.list_open_tally_entries(lot_id),
    }


def assert_scenario(result: dict[str, object]) -> None:
    lot = result["lot"]
    assert lot["in_tube_count"] == 120
    assert lot["out_tube_count"] in (None, 120), (
        f"并发后正式计数被改成 {lot['out_tube_count']}，差额十二支被对齐按钮吃掉"
    )
    statuses = {k: v["status"] for k, v in result["outcomes"].items()}  # type: ignore[index]
    assert statuses["bad_108"] == 400, "差额笔必须被服务拒绝"
    assert any(int(e["delta_tubes"]) == 12 for e in result["audit_trail"]), "编年必须留痕差额十二支"
    if lot["out_tube_count"] == 120:
        assert result["open_shadow"] == [], "正式计数已对齐却残留开放影子条，属于混用落库"


if __name__ == "__main__":
    report = run_scenario()
    assert_scenario(report)
    print("race scenario OK")
    print("outcomes:", report["outcomes"])
    print("lot:", report["lot"])
    print("audit entries:", report["audit_trail"])
