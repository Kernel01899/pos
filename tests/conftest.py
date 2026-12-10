import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture
def app_module(tmp_path, monkeypatch):
    """Carga app.py con una base de datos nueva en una carpeta temporal."""
    monkeypatch.setenv("DB_DIR", str(tmp_path))
    monkeypatch.delenv("POS_USER", raising=False)
    monkeypatch.delenv("POS_PASSWORD", raising=False)
    monkeypatch.delenv("POS_USERS", raising=False)
    monkeypatch.delenv("REQUIRE_AUTH", raising=False)
    monkeypatch.delenv("ATH_PUBLIC_TOKEN", raising=False)
    sys.modules.pop("app", None)
    sys.modules.pop("ath", None)
    module = importlib.import_module("app")
    yield module
    sys.modules.pop("app", None)
    sys.modules.pop("ath", None)


@pytest.fixture
def client(app_module):
    return app_module.app.test_client()


@pytest.fixture
def products(client):
    return {p["name"]: p for p in client.get("/api/products").get_json()}
