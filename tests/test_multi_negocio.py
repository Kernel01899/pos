"""Kaja con varios negocios: aislamiento, login, 2FA, usuarios y Consola del creador."""
import importlib
import sqlite3
import sys

import psycopg
import pyotp
import pytest

from conftest import CASHIER, OWNER, login, make_negocio


def sell(client, pid, qty=1, method="efectivo"):
    return client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": qty}], "payment_method": method})


@pytest.fixture
def two_shops(app_module, client):
    """El negocio de prueba (ana) y otro (berta), cada uno con una venta."""
    make_negocio(app_module, "Panadería Berta", users=[("berta", "clave-de-berta", "dueno")])
    other = login(app_module, "berta", "clave-de-berta")
    a_prod = client.post("/api/products", json={"name": "Solo de Ana", "price": 5, "stock": 10}).get_json()
    a_sale = sell(client, a_prod["id"]).get_json()
    b_prod = other.get("/api/products").get_json()[0]
    sell(other, b_prod["id"], 2)
    return client, other, a_prod, a_sale


# --------------------------------------------------------------- Aislamiento
def test_one_business_cannot_see_another(two_shops):
    ana, berta, a_prod, a_sale = two_shops
    assert "Solo de Ana" not in [p["name"] for p in berta.get("/api/products").get_json()]
    assert len(berta.get("/api/sales").get_json()) == 1
    assert berta.get(f"/recibo/{a_sale['id']}").status_code == 404
    assert berta.post(f"/api/sales/{a_sale['id']}/void", json={"reason": "x"}).status_code == 404
    assert sell(berta, a_prod["id"]).status_code == 400  # no existe para ella
    assert berta.put(f"/api/products/{a_prod['id']}", json={"price": 0.01}).status_code == 404
    assert berta.delete(f"/api/products/{a_prod['id']}").status_code == 404
    assert berta.get("/api/reports/summary?period=today").get_json()["sales_count"] == 1
    assert "Solo de Ana" not in berta.get("/api/reports/sales.csv?period=all").get_data(as_text=True)
    assert all("Solo de Ana" not in (e["details"] or "") for e in berta.get("/api/audit").get_json())
    assert berta.get("/api/backup").get_json()["sales"][0]["total"] != a_sale["total"]
    # Y Ana sigue viendo lo suyo.
    assert ana.get("/api/reports/summary?period=today").get_json()["total"] == a_sale["total"]


def test_database_enforces_isolation(app_module, two_shops, database_url):
    """Aunque una consulta olvide filtrar por negocio, PostgreSQL no deja pasar nada."""
    _, _, a_prod, _ = two_shops
    db = app_module.database.DB(database_url)
    try:
        # Sin negocio en la sesión: no se ve nada.
        assert db.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"] == 0
        berta_id = db.execute("SELECT id FROM negocios WHERE nombre = 'Panadería Berta'").fetchone()["id"]
        db.set_negocio(berta_id)
        assert db.execute("SELECT * FROM products WHERE id = ?", (a_prod["id"],)).fetchone() is None
        assert db.execute("UPDATE products SET price = 0 WHERE id = ?", (a_prod["id"],)).rowcount == 0
        # No puede escribir filas a nombre de otro negocio.
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(
                "INSERT INTO products (negocio_id, name, price, created_at) VALUES (?, 'x', 1, 'hoy')",
                (berta_id - 1,),
            )
    finally:
        db.close()


def test_usernames_are_unique_across_businesses(app_module, negocio_id):
    with pytest.raises(ValueError, match="ya existe"):
        make_negocio(app_module, "Otro", users=[("ana", "otra-clave-larga", "dueno")])


# --------------------------------------------------------------------- Login
def test_login_required(app_module, negocio_id):
    c = app_module.app.test_client()
    assert c.get("/api/products").status_code == 401
    r = c.get("/")
    assert r.status_code == 302 and r.headers["Location"].endswith("/login")
    assert c.get("/login").status_code == 200
    assert c.get("/healthz").status_code == 200
    assert c.post("/api/login", json={"username": "ana", "password": "mal"}).status_code == 401
    assert c.post("/api/login", json={"username": "nadie", "password": "mal"}).status_code == 401


def test_logout(client):
    assert client.get("/api/products").status_code == 200
    client.post("/api/logout")
    assert client.get("/api/products").status_code == 401


def test_login_page_has_no_inline_code(app_module):
    html = app_module.app.test_client().get("/login").get_data(as_text=True)
    assert "style=" not in html and "<script>" not in html


def test_cross_site_post_is_refused(client, products):
    pid = products["Agua 16oz"]["id"]
    r = client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}]},
                    headers={"Origin": "https://malo.example"})
    assert r.status_code == 403
    ok = client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}]},
                     headers={"Origin": "http://localhost"})
    assert ok.status_code == 201


def test_session_cookie_flags(app_module, negocio_id):
    c = app_module.app.test_client()
    r = c.post("/api/login", json={"username": OWNER[0], "password": OWNER[1]})
    cookie = r.headers["Set-Cookie"]
    assert "kaja_session=" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie


def test_secret_key_is_required(database_url, monkeypatch):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    sys.modules.pop("app", None)
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        importlib.import_module("app")
    sys.modules.pop("app", None)


# ------------------------------------------------------------------------ 2FA
def test_two_factor_login(app_module, client):
    setup = client.post("/api/2fa/setup").get_json()
    assert setup["uri"].startswith("otpauth://totp/Kaja:ana")
    assert client.post("/api/2fa/enable", json={"code": "000000"}).status_code == 400
    code = pyotp.TOTP(setup["secret"]).now()
    assert client.post("/api/2fa/enable", json={"code": code}).status_code == 200
    assert client.get("/api/me").get_json()["has_2fa"] is True  # la sesión actual sigue

    c = app_module.app.test_client()
    r = c.post("/api/login", json={"username": OWNER[0], "password": OWNER[1]})
    assert r.status_code == 401 and r.get_json()["need_code"] is True
    r = c.post("/api/login", json={"username": OWNER[0], "password": OWNER[1], "code": "123456"})
    assert r.status_code == 401
    login(app_module, *OWNER, code=pyotp.TOTP(setup["secret"]).now())


# ------------------------------------------------------------------- Usuarios
def test_owner_manages_users(app_module, client, cashier):
    users = {u["username"]: u for u in client.get("/api/usuarios").get_json()}
    assert set(users) == {"ana", "luis"}
    r = client.post("/api/usuarios", json={"username": "Pepe", "password": "clave-de-pepe", "role": "cajero"})
    assert r.status_code == 201 and r.get_json()["username"] == "pepe"
    assert client.post("/api/usuarios", json={"username": "pepe", "password": "clave-de-pepe"}).status_code == 400
    assert client.post("/api/usuarios", json={"username": "corta", "password": "123"}).status_code == 400
    assert client.post("/api/usuarios", json={"username": "x", "password": "y" * 9, "role": "creador"}).status_code == 400
    login(app_module, "pepe", "clave-de-pepe")

    # Desactivar al cajero cierra su sesión abierta.
    assert client.put(f"/api/usuarios/{users['luis']['id']}", json={"active": False}).status_code == 200
    assert cashier.get("/api/products").status_code == 401
    assert app_module.app.test_client().post("/api/login", json={"username": "luis", "password": CASHIER[1]}).status_code == 401

    # El dueño no se puede quitar a sí mismo.
    assert client.put(f"/api/usuarios/{users['ana']['id']}", json={"active": False}).status_code == 400
    assert client.put(f"/api/usuarios/{users['ana']['id']}", json={"role": "cajero"}).status_code == 400


def test_owner_cannot_touch_other_business_users(app_module, client):
    make_negocio(app_module, "Otro", users=[("berta", "clave-de-berta", "dueno")])
    berta = next(u for u in login(app_module, "berta", "clave-de-berta").get("/api/usuarios").get_json())
    assert client.put(f"/api/usuarios/{berta['id']}", json={"password": "nueva-clave-123"}).status_code == 404


def test_change_password(app_module, client):
    assert client.post("/api/password", json={"current": "mal", "new": "otra-clave-larga"}).status_code == 403
    assert client.post("/api/password", json={"current": OWNER[1], "new": "otra-clave-larga"}).status_code == 200
    assert client.get("/api/products").status_code == 200  # esta sesión sigue
    login(app_module, OWNER[0], "otra-clave-larga")


def test_ath_tokens_are_stored_encrypted(app_module, client, database_url):
    client.put("/api/negocio", json={"ath_public_token": "token-publico-123"})
    with psycopg.connect(database_url) as conn:
        stored = conn.execute("SELECT ath_public_token FROM negocios").fetchone()[0]
    assert stored and "token-publico-123" not in stored
    assert "token-publico-123" not in client.get("/api/negocio").get_data(as_text=True)
    assert client.get("/api/config").get_json()["ath_enabled"] is True


# ------------------------------------------------------------ Consola creador
@pytest.fixture
def creador(app_module, negocio_id):
    db = app_module.database.DB()
    app_module.cuentas.crear_usuario(db, None, "yo", "clave-del-creador", "creador")
    db.close()
    return login(app_module, "yo", "clave-del-creador")


def test_creator_console(app_module, creador, client, products):
    sell(client, products["Agua 16oz"]["id"], 2)
    assert creador.get("/consola").status_code == 200
    negocios = creador.get("/api/consola/negocios").get_json()
    assert len(negocios) == 1
    n = negocios[0]
    assert n["nombre"] == "Colmado Demo" and n["ventas_30d"] == 1 and n["total_30d"] == 3.35 and n["usuarios"] == 2

    # El creador no entra a los datos de los negocios.
    for url in ("/api/products", "/api/sales", "/api/reports/summary", "/api/audit", "/api/backup"):
        assert creador.get(url).status_code == 403, url
    assert creador.get("/").status_code == 302
    # Y los negocios no entran a la Consola.
    assert client.get("/api/consola/negocios").status_code == 403
    assert client.get("/consola").status_code == 403


def test_creator_creates_and_suspends_business(app_module, creador, client):
    r = creador.post("/api/consola/negocios",
                     json={"nombre": "Barra Nueva", "dueno": "carla", "clave": "clave-de-carla", "ejemplo": True})
    assert r.status_code == 201
    carla = login(app_module, "carla", "clave-de-carla")
    assert len(carla.get("/api/products").get_json()) == 4
    assert creador.post("/api/consola/negocios", json={"nombre": "Sin dueño"}).status_code == 400

    nid = r.get_json()["id"]
    assert creador.put(f"/api/consola/negocios/{nid}", json={"estado": "suspendido"}).status_code == 200
    assert carla.get("/api/products").status_code == 403  # sesión abierta, bloqueada
    r = app_module.app.test_client().post("/api/login", json={"username": "carla", "password": "clave-de-carla"})
    assert r.status_code == 403
    assert client.get("/api/products").status_code == 200  # los demás siguen
    assert creador.put(f"/api/consola/negocios/{nid}", json={"estado": "raro"}).status_code == 400


# ------------------------------------------------------------- Importar SQLite
def test_import_old_sqlite(app_module, tmp_path, monkeypatch):
    old = tmp_path / "kaja.db"
    src = sqlite3.connect(old)
    src.executescript(
        """
        CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, category TEXT, price REAL, stock INTEGER,
            low_stock_threshold INTEGER, created_at TEXT, ivu_rate REAL, active INTEGER);
        CREATE TABLE sales (id INTEGER PRIMARY KEY, created_at TEXT, subtotal REAL, ivu REAL, total REAL,
            payment_method TEXT, ath_reference TEXT, user TEXT);
        CREATE TABLE sale_items (id INTEGER PRIMARY KEY, sale_id INTEGER, product_id INTEGER, product_name TEXT,
            quantity INTEGER, unit_price REAL, line_total REAL);
        CREATE TABLE audit_log (id INTEGER PRIMARY KEY, created_at TEXT, user TEXT, action TEXT, details TEXT);
        INSERT INTO products VALUES (7, 'Mallorca', 'Panadería', 2.5, 9, 3, '2026-11-01T10:00:00', 0.115, 1);
        INSERT INTO sales VALUES (40, '2026-11-02T10:00:00', 5, 0.58, 5.58, 'efectivo', NULL, 'ana');
        INSERT INTO sale_items VALUES (1, 40, 7, 'Mallorca', 2, 2.5, 5);
        INSERT INTO audit_log VALUES (1, '2026-11-02T10:00:00', 'ana', 'venta', '#40 $5.58 efectivo');
        """
    )
    src.close()
    monkeypatch.setenv("POS_USERS", "vieja:corta:dueno,caja:1234:cajero")
    sys.modules.pop("manage", None)
    manage = importlib.import_module("manage")
    db = app_module.database.DB()
    nid, counts = manage.importar_sqlite(db, str(old), "Colmado Viejo", manage._usuarios_env())
    db.close()
    assert counts == {"productos": 1, "ventas": 1, "usuarios": 2}

    owner = login(app_module, "vieja", "corta")  # las claves de antes siguen sirviendo
    assert [p["name"] for p in owner.get("/api/products").get_json()] == ["Mallorca"]
    sale = owner.get("/api/sales").get_json()[0]
    assert sale["total"] == 5.58 and sale["user"] == "ana" and sale["items"][0]["product_name"] == "Mallorca"
    assert owner.get(f"/recibo/{sale['id']}").status_code == 200
    assert login(app_module, "caja", "1234").get("/api/config").get_json()["role"] == "cajero"


# ------------------------------------------------------------------- Versión
def test_version_is_visible(app_module, client):
    version = app_module.VERSION
    assert version.count(".") == 2
    assert app_module.app.test_client().get("/healthz").get_json()["version"] == version
    assert client.get("/api/config").get_json()["version"] == version
    assert f"Kaja v{version}" in client.get("/").get_data(as_text=True)
    assert f"Kaja v{version}" in app_module.app.test_client().get("/login").get_data(as_text=True)


def test_changelog_matches_version(app_module):
    sys.path.insert(0, str(app_module.os.path.dirname(app_module.__file__)))
    versiones = importlib.import_module("scripts.versiones")
    sections = versiones.parse(open(app_module.os.path.join(app_module.os.path.dirname(app_module.__file__), "CHANGELOG.md"), encoding="utf-8").read())
    assert sections[0]["version"] == app_module.VERSION
    versions = [versiones.as_tuple(s["version"]) for s in sections]
    assert versions == sorted(versions, reverse=True)  # de la más nueva a la más vieja
    assert all(s["commit"] for s in sections[1:])  # las ya mergeadas dicen su commit
