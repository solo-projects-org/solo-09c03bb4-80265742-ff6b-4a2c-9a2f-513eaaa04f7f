"""pytest 夹具：每个测试使用独立临时 SQLite 与 FastAPI TestClient。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

# 必须在导入 app.main 之前设置，避免模块级 app 使用仓库内默认数据目录。
os.environ.setdefault(
    "FIN_DW_DB", str(Path(tempfile.gettempdir()) / "fin_dw_pytest_default.sqlite")
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import Database  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "test_fin_dw.sqlite"))
    yield database


@pytest.fixture
def client(db):
    app = create_app(db)
    with TestClient(app) as test_client:
        yield test_client
