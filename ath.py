"""
Cliente mínimo de la API "Payment Button" de ATH Móvil Business.

Documentación oficial: https://github.com/evertec/ATHM-Payment-Button-API

Flujo para cobrar en caja:
  1. create_payment(): crea el cobro; ATH Móvil le envía una notificación
     al teléfono del cliente. Devuelve ecommerceId y auth_token.
  2. find_payment(): se consulta hasta que el cliente lo confirme
     (ecommerceStatus = CONFIRM) o lo cancele / expire (CANCEL).
  3. authorize(): con el auth_token, ATH debita al cliente
     (ecommerceStatus = COMPLETED, con referenceNumber).
  - cancel_payment(): cancela un cobro que aún no se completó.
  - refund(): devuelve un pago completado (requiere el token privado).

Cada negocio guarda sus tokens en Admin → Métodos de pago. Sin token
público, la app usa el modo simulado.
"""
import json
import os
import urllib.error
import urllib.request

BASE_URL = os.environ.get("ATH_BASE_URL", "https://payments.athmovil.com/api/business-transaction/ecommerce")
TIMEOUT_SECONDS = 15
# Tiempo que el cliente tiene para aceptar el cobro en su teléfono (120–600).
PAYMENT_TIMEOUT = int(os.environ.get("ATH_PAYMENT_TIMEOUT", 300))

MIN_TOTAL = 1.00
MAX_TOTAL = 1500.00


class ATHError(Exception):
    pass


def request(path, payload=None, bearer=None):
    """POST a la API de ATH. Devuelve el campo "data" de la respuesta."""
    body = json.dumps(payload).encode() if payload is not None else b""
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=body,
        method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    if bearer:
        req.add_header("Authorization", f"Bearer {bearer}")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read() or b"{}")
        except ValueError:
            raise ATHError(f"ATH Móvil respondió {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise ATHError(f"No se pudo conectar con ATH Móvil: {exc}") from exc

    if data.get("status") != "success":
        raise ATHError(data.get("message") or data.get("errorcode") or "ATH Móvil rechazó la operación")
    return data.get("data") or {}


def _money(cents):
    return f"{cents / 100:.2f}"


class Cuenta:
    """La cuenta ATH Business de un negocio (cada negocio tiene sus tokens)."""

    def __init__(self, public_token="", private_token=""):
        self.public_token = public_token or ""
        self.private_token = private_token or ""

    @property
    def enabled(self) -> bool:
        return bool(self.public_token)

    def create_payment(self, *, phone, total_cents, subtotal_cents, tax_cents, items, metadata1, metadata2=""):
        return request(
            "/payment",
            {
                "env": "production",
                "publicToken": self.public_token,
                "timeout": str(PAYMENT_TIMEOUT),
                "total": _money(total_cents),
                "subtotal": _money(subtotal_cents),
                "tax": _money(tax_cents),
                "metadata1": metadata1[:40],
                "metadata2": metadata2[:40],
                "items": [
                    {
                        "name": it["product_name"][:40],
                        "description": it["product_name"][:40],
                        "quantity": str(it["quantity"]),
                        "price": f"{it['unit_price']:.2f}",
                        "tax": None,
                        "metadata": None,
                    }
                    for it in items
                ],
                "phoneNumber": phone,
            },
        )

    def find_payment(self, ecommerce_id):
        return request("/business/findPayment", {"ecommerceId": ecommerce_id, "publicToken": self.public_token})

    def authorize(self, auth_token):
        return request("/authorization", None, bearer=auth_token)

    def cancel_payment(self, ecommerce_id):
        return request("/business/cancel", {"ecommerceId": ecommerce_id, "publicToken": self.public_token})

    def refund(self, reference_number, amount, message):
        if not self.private_token:
            raise ATHError("Falta el token privado de ATH Móvil para hacer devoluciones")
        return request(
            "/refund",
            {
                "publicToken": self.public_token,
                "privateToken": self.private_token,
                "referenceNumber": reference_number,
                "amount": f"{amount:.2f}",
                "message": message[:50],
            },
        )
