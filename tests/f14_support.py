"""glassdraw-14 红测共享夹具。

每个用例使用独立临时库，避免与 tests/test_smoke.py 的库文件互相干扰。
所有 f14 测试文件都 `from f14_support import ...`（pytest.ini 已把 tests 放进 pythonpath）。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_TMP_DIR = Path(tempfile.mkdtemp(prefix="gd_f14_"))


@pytest.fixture()
def f14_db(monkeypatch):
    """指向全新临时库并初始化种子，返回库路径。"""
    db_path = _TMP_DIR / "f14_case.db"
    if db_path.exists():
        db_path.unlink()
    monkeypatch.setenv("GLASSDRAW_DB", str(db_path))
    # config 在导入时读环境变量；这里直接改配置对象，保证连接落到临时库。
    from backend import config

    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    from backend.db import connection as conn_mod

    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_path))
    conn_mod.init_database(force_seed=True)
    return db_path


@pytest.fixture()
def client(f14_db):
    from backend.main import app

    return TestClient(app)


@pytest.fixture()
def token(client):
    r = client.post("/api/v1/auth/login", json={"username": "op01", "password": "op01"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.fixture()
def auth_headers(token):
    return {"Authorization": f"Bearer {token}"}


def make_lot(client, headers, in_tube_count: int, out_tube_count=None) -> int:
    """经服务层建批次，返回 lot_id；可直接落初始出窑数制造差额夹具。"""
    from backend.shipping import service as ship_svc

    payload = {"in_tube_count": in_tube_count}
    result = ship_svc.create_ship_lot(payload)
    lot_id = int(result["lot"]["id"])
    if out_tube_count is not None:
        from backend.db.connection import get_connection

        conn = get_connection()
        try:
            conn.execute(
                "UPDATE ship_lots SET out_tube_count = ? WHERE id = ?",
                (out_tube_count, lot_id),
            )
            conn.commit()
        finally:
            conn.close()
    return lot_id


def fetch_lot(lot_id: int) -> dict:
    from backend.db.connection import get_connection

    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM ship_lots WHERE id = ?", (lot_id,)).fetchone()
        return dict(row)
    finally:
        conn.close()
