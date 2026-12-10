import importlib
import sqlite3
import sys
from datetime import datetime, timezone

import pytest


def stock_of(client, pid):
    return next(p for p in client.get("/api/products").get_json() if p["id"] == pid)["stock"]


# ------------------------------------------------------------------ Ventas
def test_sale_computes_ivu_and_lowers_stock(client, products):
    cafe = products["Café con leche"]
    r = client.post("/api/sales", json={"items": [{"product_id": cafe["id"], "quantity": 2}], "payment_method": "efectivo"})
    assert r.status_code == 201
    sale = r.get_json()
    assert sale["subtotal"] == 7.00
    assert sale["ivu"] == 0.81  # 7.00 * 11.5% = 0.805 -> 0.81 (half-up)
    assert sale["total"] == 7.81
    assert stock_of(client, cafe["id"]) == cafe["stock"] - 2


def test_repeated_product_cannot_oversell(client, products):
    emp = products["Empanada de pollo"]  # stock 4
    items = [{"product_id": emp["id"], "quantity": 3}, {"product_id": emp["id"], "quantity": 3}]
    r = client.post("/api/sales", json={"items": items, "payment_method": "efectivo"})
    assert r.status_code == 400
    assert stock_of(client, emp["id"]) == 4


def test_failed_sale_changes_nothing(client, products):
    agua, emp = products["Agua 16oz"], products["Empanada de pollo"]
    items = [{"product_id": agua["id"], "quantity": 1}, {"product_id": emp["id"], "quantity": 99}]
    assert client.post("/api/sales", json={"items": items}).status_code == 400
    assert stock_of(client, agua["id"]) == agua["stock"]
    assert client.get("/api/sales").get_json() == []


@pytest.mark.parametrize("method", ["lo-que-sea", "", None])
def test_invalid_payment_method(client, products, method):
    pid = products["Agua 16oz"]["id"]
    r = client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}], "payment_method": method})
    assert r.status_code == 400


def test_ath_reference_only_for_ath(client, products):
    pid = products["Agua 16oz"]["id"]
    ath = client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}], "payment_method": "ath_movil"}).get_json()
    cash = client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}], "payment_method": "efectivo"}).get_json()
    assert ath["ath_reference"].startswith("ATH-SIM-")
    assert cash["ath_reference"] is None


def test_exempt_product_has_no_ivu(client):
    p = client.post("/api/products", json={"name": "Leche", "price": 2, "stock": 5, "ivu_rate": 0}).get_json()
    sale = client.post("/api/sales", json={"items": [{"product_id": p["id"], "quantity": 1}]}).get_json()
    assert sale["ivu"] == 0 and sale["total"] == 2.0


def test_bad_json_body(client):
    assert client.post("/api/sales", data="no es json", content_type="application/json").status_code == 400
    assert client.post("/api/products", data="[]", content_type="application/json").status_code == 400


# --------------------------------------------------------------- Productos
@pytest.mark.parametrize(
    "payload",
    [{"price": -5}, {"name": ""}, {"stock": -1}, {"price": "abc"}, {"price": "nan"}, {"ivu_rate": 2}],
)
def test_update_validates(client, products, payload):
    pid = products["Agua 16oz"]["id"]
    assert client.put(f"/api/products/{pid}", json=payload).status_code == 400


def test_update_keeps_missing_fields(client, products):
    agua = products["Agua 16oz"]
    updated = client.put(f"/api/products/{agua['id']}", json={"price": 1.75}).get_json()
    assert updated["price"] == 1.75 and updated["name"] == agua["name"] and updated["stock"] == agua["stock"]


def test_delete_archives_and_404s(client, products):
    pid = products["Agua 16oz"]["id"]
    client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}]})
    assert client.delete(f"/api/products/{pid}").status_code == 200
    assert pid not in [p["id"] for p in client.get("/api/products").get_json()]
    assert client.delete(f"/api/products/{pid}").status_code == 404
    assert client.delete("/api/products/9999").status_code == 404
    # La venta vieja sigue en el historial.
    assert client.get("/api/sales").get_json()[0]["items"][0]["product_name"] == "Agua 16oz"
    # Y no se puede vender un producto archivado.
    assert client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}]}).status_code == 400


# ----------------------------------------------------------------- Ventas GET
@pytest.mark.parametrize("limit,status", [("abc", 400), ("-1", 200), ("5000", 200)])
def test_sales_limit(client, limit, status):
    assert client.get(f"/api/sales?limit={limit}").status_code == status


# ----------------------------------------------------------------- Reportes
def test_today_uses_local_midnight(app_module, monkeypatch):
    # 10 de diciembre, 1:00 AM UTC = 9 de diciembre, 9:00 PM en Puerto Rico.
    fixed = datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc)

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    monkeypatch.setattr(app_module, "datetime", FakeDatetime)
    # Medianoche del 9 de diciembre en PR = 04:00 UTC del 9.
    assert app_module._period_start("today") == "2026-12-09T04:00:00"


def test_top_products_survive_rename(client, products):
    pid = products["Agua 16oz"]["id"]
    client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}]})
    client.put(f"/api/products/{pid}", json={"name": "Agua 16 oz"})
    client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 2}]})
    top = client.get("/api/reports/summary?period=today").get_json()["top_products"]
    assert top == [{"product_name": "Agua 16 oz", "qty": 3, "revenue": 4.5}]


def test_summary_rejects_unknown_period(client):
    assert client.get("/api/reports/summary?period=siglo").status_code == 400


def test_low_stock(client):
    names = [p["name"] for p in client.get("/api/reports/low-stock").get_json()]
    assert names == ["Empanada de pollo"]


# --------------------------------------------------------------- Seguridad
def test_basic_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_DIR", str(tmp_path))
    monkeypatch.setenv("POS_USER", "caja")
    monkeypatch.setenv("POS_PASSWORD", "secreto")
    sys.modules.pop("app", None)
    client = importlib.import_module("app").app.test_client()
    sys.modules.pop("app", None)
    assert client.get("/api/products").status_code == 401
    assert client.get("/api/products", auth=("caja", "mal")).status_code == 401
    assert client.get("/api/products", auth=("caja", "secreto")).status_code == 200
    assert client.get("/healthz").status_code == 200


def test_migrates_old_database(tmp_path, monkeypatch):
    # Base de datos con el esquema anterior (sin ivu_rate ni active).
    db = sqlite3.connect(tmp_path / "negocito.db")
    db.execute(
        "CREATE TABLE products (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
        "category TEXT DEFAULT 'General', price REAL NOT NULL, stock INTEGER NOT NULL DEFAULT 0, "
        "low_stock_threshold INTEGER NOT NULL DEFAULT 5, created_at TEXT NOT NULL)"
    )
    db.execute("INSERT INTO products (name, price, stock, created_at) VALUES ('Viejo', 1, 3, '2026-01-01')")
    db.commit()
    db.close()
    monkeypatch.setenv("DB_DIR", str(tmp_path))
    sys.modules.pop("app", None)
    client = importlib.import_module("app").app.test_client()
    sys.modules.pop("app", None)
    prods = client.get("/api/products").get_json()
    assert [(p["name"], p["ivu_rate"]) for p in prods] == [("Viejo", 0.115)]
