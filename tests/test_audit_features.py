import csv
import importlib
import io
import sqlite3
import sys

import pytest


def load_app(tmp_path, monkeypatch, **env):
    monkeypatch.setenv("DB_DIR", str(tmp_path))
    for key in ("POS_USER", "POS_PASSWORD", "POS_USERS", "REQUIRE_AUTH"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    sys.modules.pop("app", None)
    try:
        return importlib.import_module("app")
    finally:
        sys.modules.pop("app", None)


def sell(client, pid, qty=1, method="efectivo", **kw):
    return client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": qty}], "payment_method": method}, **kw)


# --------------------------------------------------------------- Seguridad
def test_require_auth_refuses_to_start_without_password(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="contraseña"):
        load_app(tmp_path, monkeypatch, REQUIRE_AUTH="1")


def test_multiple_users_and_sale_records_user(tmp_path, monkeypatch):
    m = load_app(tmp_path, monkeypatch, REQUIRE_AUTH="1", POS_USERS="ana:clave1,luis:clave2")
    c = m.app.test_client()
    pid = c.get("/api/products", auth=("ana", "clave1")).get_json()[0]["id"]
    sale = sell(c, pid, auth=("luis", "clave2")).get_json()
    assert sale["user"] == "luis"
    audit = c.get("/api/audit", auth=("ana", "clave1")).get_json()
    assert audit[0]["user"] == "luis" and audit[0]["action"] == "venta"


def test_bad_users_format(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="POS_USERS"):
        load_app(tmp_path, monkeypatch, POS_USERS="sinclave")


def test_lockout_after_failures(tmp_path, monkeypatch):
    m = load_app(tmp_path, monkeypatch, POS_USER="caja", POS_PASSWORD="secreto")
    c = m.app.test_client()
    for _ in range(m.MAX_LOGIN_FAILURES):
        assert c.get("/api/products", auth=("caja", "mal")).status_code == 401
    # Bloqueado aunque ahora ponga la clave correcta.
    assert c.get("/api/products", auth=("caja", "secreto")).status_code == 429
    # Otra IP no está bloqueada.
    assert c.get("/api/products", auth=("caja", "secreto"), environ_base={"REMOTE_ADDR": "10.0.0.9"}).status_code == 200


def test_security_headers(client):
    r = client.get("/")
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get("/api/products").headers["Cache-Control"] == "no-store"


def test_no_inline_styles_or_scripts(client):
    # La CSP bloquea estilos y scripts en línea: la página no debe tenerlos.
    html = client.get("/").get_data(as_text=True)
    assert "style=" not in html and "<script>" not in html


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "A" * 121, "price": 1},
        {"name": "x", "category": "C" * 61, "price": 1},
        {"name": "x", "price": 1, "stock": 10**30},
        {"name": "x", "price": 1_000_000},
    ],
)
def test_size_limits(client, payload):
    assert client.post("/api/products", json=payload).status_code == 400


def test_request_too_large(client):
    r = client.post("/api/products", data="x" * 300_000, content_type="application/json")
    assert r.status_code == 413


def test_too_many_units(client, products):
    assert sell(client, products["Agua 16oz"]["id"], qty=10_001).status_code == 400


# ------------------------------------------------------------------ Recibo
def test_ivu_split_state_and_municipal(client):
    reg = client.post("/api/products", json={"name": "Regular", "price": 10, "stock": 9}).get_json()
    food = client.post("/api/products", json={"name": "Comida", "price": 10, "stock": 9, "ivu_rate": 0.07}).get_json()
    exempt = client.post("/api/products", json={"name": "Exento", "price": 5, "stock": 9, "ivu_rate": 0}).get_json()
    items = [{"product_id": p["id"], "quantity": 1} for p in (reg, food, exempt)]
    sale = client.post("/api/sales", json={"items": items, "payment_method": "efectivo"}).get_json()
    assert sale["taxable"] == 20.0 and sale["exempt"] == 5.0
    assert sale["ivu_municipal"] == 0.20  # 1% de 20
    assert sale["ivu_state"] == 1.65  # 10.5% de 10 + 6% de 10
    assert sale["ivu"] == 1.85 and sale["total"] == 26.85


def test_receipt_page(tmp_path, monkeypatch):
    m = load_app(tmp_path, monkeypatch, BUSINESS_NAME="Colmado <Ana>", MERCHANT_ID="1234567-0011")
    c = m.app.test_client()
    pid = c.get("/api/products").get_json()[0]["id"]
    sale = sell(c, pid, method="ath_movil").get_json()
    html = c.get(f"/recibo/{sale['id']}").get_data(as_text=True)
    assert "Colmado &lt;Ana&gt;" in html  # escapado
    assert "1234567-0011" in html and "IVU estatal" in html and "IVU municipal" in html
    assert sale["ath_reference"] in html
    assert c.get("/recibo/9999").status_code == 404


# ---------------------------------------------------------------- Anulación
def test_void_sale_restores_stock_and_reports(client, products):
    agua = products["Agua 16oz"]
    sale = sell(client, agua["id"], qty=3).get_json()
    assert client.post(f"/api/sales/{sale['id']}/void", json={}).status_code == 400  # falta motivo
    assert client.post(f"/api/sales/{sale['id']}/void", json={"reason": "Error de cobro"}).status_code == 200
    assert client.post(f"/api/sales/{sale['id']}/void", json={"reason": "otra vez"}).status_code == 409
    assert client.post("/api/sales/9999/void", json={"reason": "x"}).status_code == 404

    stock = next(p for p in client.get("/api/products").get_json() if p["id"] == agua["id"])["stock"]
    assert stock == agua["stock"]
    summary = client.get("/api/reports/summary?period=today").get_json()
    assert summary["sales_count"] == 0 and summary["voided_count"] == 1 and summary["total"] == 0
    # La venta no se borra: sigue en el historial y en el recibo.
    listed = client.get("/api/sales").get_json()[0]
    assert listed["void_reason"] == "Error de cobro"
    assert "ANULADA" in client.get(f"/recibo/{sale['id']}").get_data(as_text=True)


# --------------------------------------------------------------------- CSV
def test_csv_export(client, products):
    pid = products["Agua 16oz"]["id"]
    sell(client, pid, qty=2)
    s2 = sell(client, pid).get_json()
    client.post(f"/api/sales/{s2['id']}/void", json={"reason": "=HYPERLINK(\"x\")"})
    r = client.get("/api/reports/sales.csv?period=today")
    assert r.status_code == 200 and "attachment" in r.headers["Content-Disposition"]
    rows = list(csv.DictReader(io.StringIO(r.get_data(as_text=True).lstrip("﻿"))))
    assert [row["anulada"] for row in rows] == ["no", "si"]
    assert rows[0]["ivu_estatal"] == "0.32" and rows[0]["ivu_municipal"] == "0.03"
    assert rows[1]["motivo_anulacion"].startswith("'=")  # sin fórmulas para Excel
    assert client.get("/api/reports/sales.csv?period=siglo").status_code == 400


# ------------------------------------------------------------------ Backups
def test_backup_download(client, products):
    sell(client, products["Agua 16oz"]["id"])
    r = client.get("/api/backup")
    assert r.status_code == 200 and r.data[:16] == b"SQLite format 3\x00"


def test_backup_script_keeps_last_n(app_module, monkeypatch, tmp_path):
    sys.modules.pop("backup", None)
    monkeypatch.setenv("BACKUP_KEEP", "2")
    backup = importlib.import_module("backup")
    sys.modules.pop("backup", None)
    made = []
    for i in range(3):
        monkeypatch.setattr(backup, "datetime", type("D", (), {"now": staticmethod(lambda i=i: __import__("datetime").datetime(2026, 1, 1, 0, 0, i))}))
        made.append(backup.backup_once())
    left = sorted(p.name for p in (tmp_path / "backups").glob("*.db"))
    assert left == [made[1].name, made[2].name]
    db = sqlite3.connect(made[2])
    assert db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 4


def test_audit_logs_product_changes(client, products):
    pid = products["Agua 16oz"]["id"]
    client.put(f"/api/products/{pid}", json={"price": 2})
    client.delete(f"/api/products/{pid}")
    actions = [e["action"] for e in client.get("/api/audit").get_json()]
    assert actions[:2] == ["producto_archivado", "producto_editado"]
