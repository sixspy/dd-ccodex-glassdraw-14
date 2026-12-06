"""pytest 夹具注册入口。

f14 的夹具实现在 tests/f14_support.py，这里仅导入使其对 pytest 可见，
保持 conftest 极薄，避免改变默认 sys.path 行为。
"""
from f14_support import auth_headers, client, f14_db, token  # noqa: F401
