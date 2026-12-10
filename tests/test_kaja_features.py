import uuid
from datetime import datetime, timedelta, timezone

import pytest


def first_product(client):
    return client.get("/api/products").get_json()[0]


# -------------------------------------------------------------------- Roles
def test_cashier_can_sell_but_not_manage(client, cashier):
    pid = first_product(cashier)["id"]
    sale = cashier.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}]}).get_json()
    assert cashier.get(f"/recibo/{sale['id']}").status_code == 200
    assert cashier.get("/api/config").get_json()["role"] == "cajero"
    forbidden = [
        ("post", "/api/products", {"name": "x", "price": 1}),
        ("put", f"/api/products/{pid}", {"price": 0.01}),
        ("delete", f"/api/products/{pid}", None),
        ("post", f"/api/sales/{sale['id']}/void", {"reason": "x"}),
        ("get", "/api/sales", None),
        ("get", "/api/reports/summary", None),
        ("get", "/api/reports/low-stock", None),
        ("get", "/api/reports/sales.csv", None),
        ("get", "/api/audit", None),
        ("get", "/api/backup", None),
        ("get", "/api/negocio", None),
        ("put", "/api/negocio", {"nombre": "x"}),
        ("get", "/api/usuarios", None),
        ("post", "/api/usuarios", {"username": "x", "password": "y" * 9}),
    ]
    for method, url, body in forbidden:
        kw = {"json": body} if body is not None else {}
        assert getattr(cashier, method)(url, **kw).status_code == 403, url
        assert getattr(client, method)(url, **kw).status_code < 300, url


def test_service_worker_and_manifest_without_login(app_module):
    c = app_module.app.test_client()
    r = c.get("/sw.js")
    assert r.status_code == 200 and r.headers["Service-Worker-Allowed"] == "/"
    assert c.get("/manifest.webmanifest").status_code == 200


# --------------------------------------------------------------- Sin conexión
def offline_sale(pid, qty=1, **kw):
    return {
        "client_id": str(uuid.uuid4()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "payment_method": "efectivo",
        "items": [{"product_id": pid, "quantity": qty}],
        **kw,
    }


def test_offline_sale_is_idempotent(client, products):
    pid = products["Agua 16oz"]["id"]
    body = offline_sale(pid, 2)
    r1 = client.post("/api/sales/offline", json=body)
    r2 = client.post("/api/sales/offline", json=body)
    assert r1.status_code == 201 and r2.status_code == 200
    assert r2.get_json()["duplicate"] is True
    assert len(client.get("/api/sales").get_json()) == 1
    stock = next(p for p in client.get("/api/products").get_json() if p["id"] == pid)["stock"]
    assert stock == products["Agua 16oz"]["stock"] - 2


def test_offline_sale_keeps_original_time_and_short_stock(client, products):
    emp = products["Empanada de pollo"]  # stock 4
    when = datetime.now(timezone.utc) - timedelta(hours=3)
    sale = client.post("/api/sales/offline", json=offline_sale(emp["id"], 6, created_at=when.isoformat())).get_json()
    assert sale["offline"] is True and sale["warnings"]
    assert sale["created_at"] == when.replace(tzinfo=None).isoformat()
    assert "sin conexión" in client.get("/api/audit").get_json()[0]["details"]


@pytest.mark.parametrize(
    "override",
    [
        {"payment_method": "ath_movil"},
        {"client_id": "no-es-uuid"},
        {"created_at": "ayer"},
        {"created_at": "2026-01-01T10:00:00"},  # sin zona horaria
        {"created_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()},
        {"created_at": (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()},
        {"items": []},
    ],
)
def test_offline_sale_validation(client, products, override):
    body = offline_sale(products["Agua 16oz"]["id"])
    body.update(override)
    assert client.post("/api/sales/offline", json=body).status_code == 400


# ----------------------------------------------------------------- ATH real
class FakeATH:
    def __init__(self):
        self.calls = []
        self.status = "OPEN"

    def __call__(self, path, payload=None, bearer=None):
        self.calls.append((path, payload, bearer))
        if path == "/payment":
            return {"ecommerceId": "eco-1", "auth_token": "tok-1"}
        if path == "/business/findPayment":
            return {"ecommerceStatus": self.status, "referenceNumber": ""}
        if path == "/authorization":
            assert bearer == "tok-1"
            return {"ecommerceStatus": "COMPLETED", "referenceNumber": "REF-123"}
        if path in ("/business/cancel", "/refund"):
            return {}
        raise AssertionError(path)


@pytest.fixture
def ath_app(app_module, client, monkeypatch):
    r = client.put("/api/negocio", json={"ath_public_token": "pub", "ath_private_token": "priv"})
    assert r.get_json()["ath_configurado"] is True
    fake = FakeATH()
    monkeypatch.setattr(app_module.ath, "request", fake)
    return app_module, client, fake


def test_ath_full_payment_flow(ath_app):
    m, c, fake = ath_app
    assert c.get("/api/config").get_json()["ath_enabled"] is True
    pid = first_product(c)["id"]  # Agua 16oz $1.50
    # Con ATH real, la venta directa con ath_movil se rechaza.
    assert c.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}], "payment_method": "ath_movil"}).status_code == 400

    r = c.post("/api/ath/payments", json={"items": [{"product_id": pid, "quantity": 2}], "phone": "(787) 555-1234"})
    assert r.status_code == 201
    pay = r.get_json()
    path, payload, _ = fake.calls[0]
    assert payload["phoneNumber"] == "7875551234" and payload["total"] == "3.35" and payload["publicToken"] == "pub"

    assert c.get(f"/api/ath/payments/{pay['id']}").get_json()["status"] == "OPEN"
    assert c.get("/api/sales").get_json() == []  # nada vendido todavía

    fake.status = "CONFIRM"
    done = c.get(f"/api/ath/payments/{pay['id']}").get_json()
    assert done["status"] == "COMPLETED" and done["sale"]["ath_reference"] == "REF-123"
    # Consultar otra vez no duplica la venta.
    again = c.get(f"/api/ath/payments/{pay['id']}").get_json()
    assert again["sale_id"] == done["sale_id"]
    assert len(c.get("/api/sales").get_json()) == 1

    # Anular la venta devuelve el dinero en ATH.
    assert c.post(f"/api/sales/{done['sale_id']}/void", json={"reason": "devolución"}).get_json()["refunded"] is True
    path, payload, _ = fake.calls[-1]
    assert path == "/refund" and payload["referenceNumber"] == "REF-123" and payload["privateToken"] == "priv"


def test_ath_cancel_and_expired(ath_app):
    m, c, fake = ath_app
    pid = first_product(c)["id"]
    p1 = c.post("/api/ath/payments", json={"items": [{"product_id": pid, "quantity": 1}], "phone": "7875551234"}).get_json()
    assert c.post(f"/api/ath/payments/{p1['id']}/cancel").status_code == 200
    assert c.post(f"/api/ath/payments/{p1['id']}/cancel").status_code == 409
    p2 = c.post("/api/ath/payments", json={"items": [{"product_id": pid, "quantity": 1}], "phone": "7875551234"}).get_json()
    fake.status = "CANCEL"
    assert c.get(f"/api/ath/payments/{p2['id']}").get_json()["status"] == "CANCEL"
    assert c.get("/api/sales").get_json() == []


@pytest.mark.parametrize("phone,qty,status", [("123", 1, 400), ("7875551234", 0, 400)])
def test_ath_validation(ath_app, phone, qty, status):
    _, c, _ = ath_app
    pid = first_product(c)["id"]
    assert c.post("/api/ath/payments", json={"items": [{"product_id": pid, "quantity": qty}], "phone": phone}).status_code == status


def test_ath_total_limits(ath_app):
    _, c, _ = ath_app
    cheap = c.post("/api/products", json={"name": "Chicle", "price": 0.25, "stock": 9}).get_json()
    r = c.post("/api/ath/payments", json={"items": [{"product_id": cheap["id"], "quantity": 1}], "phone": "7875551234"})
    assert r.status_code == 400 and "1.00" in r.get_json()["error"]


def test_ath_error_is_reported(ath_app, monkeypatch):
    m, c, _ = ath_app

    def boom(*a, **k):
        raise m.ath.ATHError("token inválido")

    monkeypatch.setattr(m.ath, "request", boom)
    pid = first_product(c)["id"]
    r = c.post("/api/ath/payments", json={"items": [{"product_id": pid, "quantity": 1}], "phone": "7875551234"})
    assert r.status_code == 502 and "token inválido" in r.get_json()["error"]


def test_simulated_ath_still_works_without_token(client, products):
    pid = products["Agua 16oz"]["id"]
    sale = client.post("/api/sales", json={"items": [{"product_id": pid, "quantity": 1}], "payment_method": "ath_movil"}).get_json()
    assert sale["ath_reference"].startswith("ATH-SIM-")
    assert client.post("/api/ath/payments", json={}).status_code == 400
    # Anular una venta simulada no intenta devolver nada.
    assert client.post(f"/api/sales/{sale['id']}/void", json={"reason": "x"}).get_json()["refunded"] is False


# ------------------------------------------------------------------- Nombre
def test_page_says_kaja(client):
    html = client.get("/").get_data(as_text=True)
    assert "Kaja" in html and "Negocito" not in html
