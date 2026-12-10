"""
Las pruebas usan un PostgreSQL de verdad (RLS no se puede probar con SQLite).

TEST_ADMIN_DATABASE_URL apunta a un superusuario; cada prueba recibe una base
de datos nueva, propiedad del rol sin privilegios kaja_app (como en producción).
"""
import importlib
import os
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ADMIN_URL = os.environ.get("TEST_ADMIN_DATABASE_URL", "postgresql://postgres@127.0.0.1:5433/postgres")
APP_ROLE, APP_PASSWORD = "kaja_app", "kaja_app_test"
SECRET = "prueba-" + "x" * 40
OWNER = ("ana", "clave-de-ana")
CASHIER = ("luis", "clave-de-luis")


@pytest.fixture(scope="session")
def pg_admin():
    conn = psycopg.connect(ADMIN_URL, autocommit=True)
    if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_ROLE,)).fetchone():
        conn.execute(f"CREATE ROLE {APP_ROLE} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD '{APP_PASSWORD}'")
    yield conn
    conn.close()


@pytest.fixture
def database_url(pg_admin, monkeypatch):
    name = f"kaja_test_{uuid.uuid4().hex[:12]}"
    pg_admin.execute(f"CREATE DATABASE {name} OWNER {APP_ROLE}")
    url = make_conninfo(ADMIN_URL, user=APP_ROLE, password=APP_PASSWORD, dbname=name)
    monkeypatch.setenv("DATABASE_URL", url)
    yield url
    pg_admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


def _fresh(*names):
    for mod in names:
        sys.modules.pop(mod, None)


@pytest.fixture
def app_module(database_url, monkeypatch):
    """app.py recién cargado, sobre una base de datos vacía."""
    monkeypatch.setenv("SECRET_KEY", SECRET)
    _fresh("app", "ath", "cuentas", "db")
    module = importlib.import_module("app")
    yield module
    _fresh("app", "ath", "cuentas", "db")


def make_negocio(m, nombre="Colmado Demo", users=(OWNER + ("dueno",), CASHIER + ("cajero",)), ejemplo=True):
    db = m.database.DB()
    try:
        db.execute("BEGIN")
        nid = m.cuentas.crear_negocio(db, nombre, ejemplo=ejemplo)
        for username, password, role in users:
            m.cuentas.crear_usuario(db, nid, username, password, role)
        db.execute("COMMIT")
    finally:
        db.close()
    return nid


def login(m, username, password, **kw):
    c = m.app.test_client()
    r = c.post("/api/login", json={"username": username, "password": password, **kw})
    assert r.status_code == 200, r.get_json()
    return c


@pytest.fixture
def negocio_id(app_module):
    return make_negocio(app_module)


@pytest.fixture
def client(app_module, negocio_id):
    """Sesión del dueño del negocio de prueba."""
    return login(app_module, *OWNER)


@pytest.fixture
def cashier(app_module, negocio_id):
    return login(app_module, *CASHIER)


@pytest.fixture
def products(client):
    return {p["name"]: p for p in client.get("/api/products").get_json()}
