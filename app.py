"""
Kaja — punto de venta
Punto de venta ligero para micronegocios en Puerto Rico: inventario,
ventas con cálculo automático de IVU, reportes, y un flujo simulado de
cobro vía "ATH Móvil" (mock — en producción se conectaría a la API real
de ATH Business en vez de competir con ella).
"""
import csv
import functools
import hmac
import io
import json
import logging
import os
import sqlite3
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, g, jsonify, render_template, request, send_file
from werkzeug.middleware.proxy_fix import ProxyFix

import ath

APP_DIR = Path(__file__).parent
# DB_DIR permite montar un volumen de Docker (o cualquier disco persistente)
# separado del código, para que los datos sobrevivan a un rebuild/redeploy.
DB_DIR = Path(os.environ.get("DB_DIR", APP_DIR))
DB_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DB_DIR / "kaja.db"
# Bases de datos creadas antes del cambio de nombre a Kaja.
LEGACY_DB_PATH = DB_DIR / "negocito.db"

# Tasa de IVU por defecto: 11.5% (10.5% estatal + 1% municipal). Cada
# producto puede tener su propia tasa (p. ej. 0 para artículos exentos).
DEFAULT_IVU_RATE = 0.115
# Parte municipal del IVU (1%); el resto de la tasa es la parte estatal.
MUNICIPAL_IVU_RATE = 0.01
# Zona horaria del negocio: define qué es "hoy" en los reportes.
LOCAL_TZ = ZoneInfo(os.environ.get("APP_TZ", "America/Puerto_Rico"))

PAYMENT_METHODS = {"ath_movil", "tarjeta", "efectivo"}
MAX_SALES_LIMIT = 200

# Límites para que nadie pueda llenar el disco o romper la app con valores absurdos.
MAX_NAME_LEN = 120
MAX_CATEGORY_LEN = 60
MAX_REASON_LEN = 200
MAX_PRICE = Decimal("100000")
MAX_STOCK = 1_000_000
MAX_QTY = 10_000
MAX_ITEMS = 200

# Datos del comerciante que salen en el recibo.
BUSINESS_NAME = os.environ.get("BUSINESS_NAME", "Kaja")
BUSINESS_ADDRESS = os.environ.get("BUSINESS_ADDRESS", "")
MERCHANT_ID = os.environ.get("MERCHANT_ID", "")  # Núm. de Registro de Comerciante


# Roles: el dueño puede todo; el cajero solo vende y ve recibos.
OWNER, CASHIER = "dueno", "cajero"
_ROLE_ALIASES = {"dueno": OWNER, "dueño": OWNER, "owner": OWNER, "admin": OWNER, "cajero": CASHIER, "cashier": CASHIER}


def _load_users():
    """Usuarios: {nombre: (clave, rol)}.

    POS_USERS="ana:clave1:dueno,luis:clave2:cajero" (sin rol = dueño), y/o
    POS_USER/POS_PASSWORD (un solo usuario, dueño).
    """
    users = {}
    if os.environ.get("POS_USER") and os.environ.get("POS_PASSWORD"):
        users[os.environ["POS_USER"]] = (os.environ["POS_PASSWORD"], OWNER)
    for entry in filter(None, (p.strip() for p in os.environ.get("POS_USERS", "").split(","))):
        parts = entry.split(":")
        name = parts[0]
        if len(parts) not in (2, 3) or not name or not parts[1]:
            raise RuntimeError(f"POS_USERS mal formado cerca de {name!r}: usa usuario:clave:rol,usuario2:clave2:rol")
        role = _ROLE_ALIASES.get(parts[2].strip().lower()) if len(parts) == 3 else OWNER
        if role is None:
            raise RuntimeError(f"Rol desconocido para {name!r}: usa dueno o cajero")
        users[name] = (parts[1], role)
    return users


USERS = _load_users()
# En Docker REQUIRE_AUTH=1: la app no arranca sin contraseña.
if os.environ.get("REQUIRE_AUTH") == "1" and not USERS:
    raise RuntimeError(
        "Falta la contraseña: define POS_USER y POS_PASSWORD (o POS_USERS) en el archivo .env. "
        "Para correr sin contraseña a propósito, pon REQUIRE_AUTH=0."
    )

# Bloqueo por fuerza bruta: tantos intentos fallidos por IP en esta ventana.
MAX_LOGIN_FAILURES = 10
LOGIN_WINDOW = timedelta(minutes=15)

log = logging.getLogger("kaja")
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024
if os.environ.get("TRUST_PROXY") == "1":
    # Detrás de Caddy/Nginx: usar la IP real del cliente para el bloqueo.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)


# ------------------------------------------------------------- Utilidades
def utc_now_iso() -> str:
    """Hora UTC sin zona, en el mismo formato que los datos ya guardados."""
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def to_cents(amount) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_cents(cents: int) -> float:
    return float(Decimal(cents) / 100)


def tax_cents(subtotal_cents: int, rate: float) -> int:
    return int((Decimal(subtotal_cents) * Decimal(str(rate))).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def split_ivu(subtotal_by_rate):
    """Separa gravable/exento e IVU estatal/municipal, en centavos."""
    taxable = exempt = state = municipal = 0
    for rate, sub in subtotal_by_rate.items():
        if rate <= 0:
            exempt += sub
            continue
        taxable += sub
        total_tax = tax_cents(sub, rate)
        muni = min(tax_cents(sub, MUNICIPAL_IVU_RATE), total_tax)
        municipal += muni
        state += total_tax - muni
    return {"taxable": taxable, "exempt": exempt, "ivu_state": state, "ivu_municipal": municipal}


def to_local(iso_utc):
    """Convierte la hora UTC guardada a la hora local del negocio."""
    return datetime.fromisoformat(iso_utc).replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ)


def current_user():
    return g.get("user") or "local"


def current_role():
    # Sin usuarios configurados (solo en tu máquina) se actúa como dueño.
    return g.get("role") or OWNER


def owner_only(view):
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if current_role() != OWNER:
            return error("Solo el dueño puede hacer esto", 403)
        return view(*args, **kwargs)

    return wrapper


def audit(db, action, details=""):
    db.execute(
        "INSERT INTO audit_log (created_at, user, action, details) VALUES (?, ?, ?, ?)",
        (utc_now_iso(), current_user(), action, details),
    )


def error(message, status=400):
    return jsonify({"error": message}), status


# ---------------------------------------------------------------- DB setup
def connect():
    # isolation_level=None: autocommit; las transacciones de varias
    # sentencias se abren explícitamente con BEGIN IMMEDIATE.
    db = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 10000")
    return db


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _columns(db, table):
    return {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}


def _migrate_legacy_db_name():
    """Renombra negocito.db → kaja.db (y sus archivos -wal/-shm) una sola vez."""
    if DB_PATH.exists() or not LEGACY_DB_PATH.exists():
        return
    for suffix in ("-wal", "-shm", ""):
        src = LEGACY_DB_PATH.with_name(LEGACY_DB_PATH.name + suffix)
        try:
            src.rename(DB_PATH.with_name(DB_PATH.name + suffix))
        except FileNotFoundError:
            pass  # no existe, u otro worker ya lo movió


def init_db():
    _migrate_legacy_db_name()
    db = connect()
    # WAL permite que los 2 workers de gunicorn lean mientras otro escribe.
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT DEFAULT 'General',
            price REAL NOT NULL,
            stock INTEGER NOT NULL DEFAULT 0,
            low_stock_threshold INTEGER NOT NULL DEFAULT 5,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            subtotal REAL NOT NULL,
            ivu REAL NOT NULL,
            total REAL NOT NULL,
            payment_method TEXT NOT NULL,
            ath_reference TEXT
        );

        CREATE TABLE IF NOT EXISTS sale_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL REFERENCES sales(id),
            product_id INTEGER,
            product_name TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            unit_price REAL NOT NULL,
            line_total REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            user TEXT NOT NULL,
            action TEXT NOT NULL,
            details TEXT
        );

        CREATE TABLE IF NOT EXISTS auth_failures (
            ip TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ath_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            user TEXT NOT NULL,
            ecommerce_id TEXT,
            auth_token TEXT,
            cart TEXT NOT NULL,
            total REAL NOT NULL,
            status TEXT NOT NULL,
            reference TEXT,
            sale_id INTEGER REFERENCES sales(id),
            message TEXT
        );
        """
    )

    # Migraciones simples para bases de datos creadas con versiones anteriores.
    db.execute("BEGIN IMMEDIATE")
    cols = _columns(db, "products")
    if "ivu_rate" not in cols:
        db.execute(f"ALTER TABLE products ADD COLUMN ivu_rate REAL NOT NULL DEFAULT {DEFAULT_IVU_RATE}")
    if "active" not in cols:
        db.execute("ALTER TABLE products ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
    sale_cols = _columns(db, "sales")
    for col, kind in [
        ("user", "TEXT"),
        ("taxable", "REAL"),
        ("exempt", "REAL"),
        ("ivu_state", "REAL"),
        ("ivu_municipal", "REAL"),
        ("voided_at", "TEXT"),
        ("void_reason", "TEXT"),
        ("voided_by", "TEXT"),
        ("client_id", "TEXT"),
        ("offline", "INTEGER NOT NULL DEFAULT 0"),
    ]:
        if col not in sale_cols:
            db.execute(f"ALTER TABLE sales ADD COLUMN {col} {kind}")
    db.execute("CREATE INDEX IF NOT EXISTS idx_sales_created_at ON sales(created_at)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_auth_failures_ip ON auth_failures(ip, created_at)")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_sales_client_id ON sales(client_id) WHERE client_id IS NOT NULL")
    db.execute("CREATE INDEX IF NOT EXISTS idx_sale_items_sale_id ON sale_items(sale_id)")

    # Seed de ejemplo si la tabla de productos está vacía. Va dentro de la
    # misma transacción para que dos workers no lo inserten dos veces.
    if db.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"] == 0:
        now = utc_now_iso()
        db.executemany(
            "INSERT INTO products (name, category, price, stock, low_stock_threshold, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("Café con leche", "Bebidas", 3.50, 40, 10, now),
                ("Pastelillo de guayaba", "Panadería", 2.25, 25, 8, now),
                ("Agua 16oz", "Bebidas", 1.50, 60, 15, now),
                ("Empanada de pollo", "Comida", 3.00, 4, 6, now),
            ],
        )
    db.execute("COMMIT")
    db.close()


# ---------------------------------------------------------- Autenticación
def _check_password(username, password):
    expected, _role = USERS.get(username or "", (None, None))
    # compare_digest también cuando el usuario no existe, para no delatarlo por tiempo.
    ok = hmac.compare_digest((password or "").encode(), (expected or "\0").encode())
    return ok and expected is not None


@app.before_request
def require_auth():
    if not USERS or request.endpoint in ("healthz", "static", "service_worker", "manifest"):
        return None

    db = get_db()
    ip = request.remote_addr or "?"
    since = (datetime.now(timezone.utc) - LOGIN_WINDOW).replace(tzinfo=None).isoformat()
    failures = db.execute(
        "SELECT COUNT(*) AS c FROM auth_failures WHERE ip = ? AND created_at >= ?", (ip, since)
    ).fetchone()["c"]
    if failures >= MAX_LOGIN_FAILURES:
        return Response("Demasiados intentos. Espera 15 minutos.", 429, {"Retry-After": "900"})

    auth = request.authorization
    if auth and auth.type == "basic":
        if _check_password(auth.username, auth.password):
            g.user = auth.username
            g.role = USERS[auth.username][1]
            if failures:
                db.execute("DELETE FROM auth_failures WHERE ip = ?", (ip,))
            return None
        db.execute("INSERT INTO auth_failures (ip, created_at) VALUES (?, ?)", (ip, utc_now_iso()))
        db.execute("DELETE FROM auth_failures WHERE created_at < ?", (since,))
    return Response(
        "Autenticación requerida", 401, {"WWW-Authenticate": 'Basic realm="Kaja", charset="UTF-8"'}
    )


@app.after_request
def security_headers(resp):
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if request.path.startswith("/api/") or request.path.startswith("/recibo/"):
        resp.headers["Cache-Control"] = "no-store"
    if request.is_secure:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp


@app.errorhandler(413)
def too_large(_e):
    return error("La petición es demasiado grande", 413)


# ------------------------------------------------------------------ Pages
@app.route("/")
def index():
    return render_template("index.html", business_name=BUSINESS_NAME)


@app.route("/sw.js")
def service_worker():
    # El service worker debe servirse desde la raíz para controlar toda la app.
    resp = app.send_static_file("sw.js")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.route("/manifest.webmanifest")
def manifest():
    resp = app.send_static_file("manifest.webmanifest")
    resp.mimetype = "application/manifest+json"
    return resp


@app.route("/healthz")
def healthz():
    get_db().execute("SELECT 1")
    return jsonify({"ok": True})


# ------------------------------------------------------------- Productos
PRODUCT_COLUMNS = "id, name, category, price, stock, low_stock_threshold, ivu_rate, created_at"


def validate_product(data, current=None):
    """Valida y normaliza los campos de un producto.

    Con `current` (edición), los campos ausentes conservan su valor actual.
    Devuelve (valores, None) o (None, mensaje_de_error).
    """
    if not isinstance(data, dict):
        return None, "El cuerpo debe ser un objeto JSON"
    current = current or {}

    def field(key, default=None):
        return data[key] if key in data else current.get(key, default)

    name = str(field("name") or "").strip()
    category = str(field("category") or "").strip() or "General"
    if len(name) > MAX_NAME_LEN or len(category) > MAX_CATEGORY_LEN:
        return None, f"Nombre máx. {MAX_NAME_LEN} caracteres y categoría máx. {MAX_CATEGORY_LEN}"
    price = field("price")
    if not name or price in (None, ""):
        return None, "Nombre y precio son requeridos"
    try:
        price = Decimal(str(price))
        stock = int(field("stock", 0) or 0)
        threshold = int(field("low_stock_threshold", 5) or 0)
        ivu_rate = Decimal(str(field("ivu_rate", DEFAULT_IVU_RATE)))
    except (TypeError, ValueError, ArithmeticError):
        return None, "Precio, cantidad, umbral e IVU deben ser numéricos"
    if not price.is_finite() or not ivu_rate.is_finite():
        return None, "Precio e IVU deben ser números válidos"
    if price < 0 or stock < 0 or threshold < 0:
        return None, "Precio, cantidad y umbral no pueden ser negativos"
    if price > MAX_PRICE or stock > MAX_STOCK or threshold > MAX_STOCK:
        return None, f"Precio máx. ${MAX_PRICE} y cantidad máx. {MAX_STOCK:,}"
    if not (0 <= ivu_rate <= 1):
        return None, "La tasa de IVU debe estar entre 0 y 1 (ej. 0.115)"

    return {
        "name": name,
        "category": category,
        "price": from_cents(to_cents(price)),
        "stock": stock,
        "low_stock_threshold": threshold,
        "ivu_rate": float(ivu_rate),
    }, None


def get_product(db, product_id):
    return db.execute(
        f"SELECT {PRODUCT_COLUMNS} FROM products WHERE id = ? AND active = 1", (product_id,)
    ).fetchone()


@app.route("/api/config", methods=["GET"])
def config():
    return jsonify(
        {
            "default_ivu_rate": DEFAULT_IVU_RATE,
            "payment_methods": sorted(PAYMENT_METHODS),
            "business_name": BUSINESS_NAME,
            "user": current_user(),
            "role": current_role(),
            "ath_enabled": ath.enabled(),
        }
    )


@app.route("/api/products", methods=["GET"])
def list_products():
    db = get_db()
    rows = db.execute(f"SELECT {PRODUCT_COLUMNS} FROM products WHERE active = 1 ORDER BY name").fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/products", methods=["POST"])
@owner_only
def create_product():
    values, err = validate_product(request.get_json(silent=True))
    if err:
        return error(err)

    db = get_db()
    cur = db.execute(
        "INSERT INTO products (name, category, price, stock, low_stock_threshold, ivu_rate, created_at) "
        "VALUES (:name, :category, :price, :stock, :low_stock_threshold, :ivu_rate, :created_at)",
        {**values, "created_at": utc_now_iso()},
    )
    audit(db, "producto_creado", f"#{cur.lastrowid} {values['name']} ${values['price']:.2f} stock {values['stock']}")
    return jsonify(dict(get_product(db, cur.lastrowid))), 201


@app.route("/api/products/<int:product_id>", methods=["PUT"])
@owner_only
def update_product(product_id):
    db = get_db()
    row = get_product(db, product_id)
    if row is None:
        return error("Producto no encontrado", 404)

    values, err = validate_product(request.get_json(silent=True), dict(row))
    if err:
        return error(err)

    db.execute(
        "UPDATE products SET name=:name, category=:category, price=:price, stock=:stock, "
        "low_stock_threshold=:low_stock_threshold, ivu_rate=:ivu_rate WHERE id=:id",
        {**values, "id": product_id},
    )
    changes = ", ".join(f"{k}: {row[k]} → {v}" for k, v in values.items() if row[k] != v)
    audit(db, "producto_editado", f"#{product_id} {changes or 'sin cambios'}")
    return jsonify(dict(get_product(db, product_id)))


@app.route("/api/products/<int:product_id>", methods=["DELETE"])
@owner_only
def delete_product(product_id):
    # Se archiva en vez de borrar, para conservar el historial de ventas.
    db = get_db()
    cur = db.execute("UPDATE products SET active = 0 WHERE id = ? AND active = 1", (product_id,))
    if cur.rowcount == 0:
        return error("Producto no encontrado", 404)
    audit(db, "producto_archivado", f"#{product_id}")
    return jsonify({"ok": True})


# ------------------------------------------------------------------ Venta
def parse_cart(items):
    """Valida las líneas del carrito y las agrupa por producto: {product_id: cantidad}."""
    if not isinstance(items, list) or not items:
        raise ValueError("La venta necesita al menos un producto")
    if len(items) > MAX_ITEMS:
        raise ValueError(f"Máximo {MAX_ITEMS} líneas por venta")
    # Si el mismo producto aparece en varias líneas, el stock se valida
    # contra la cantidad total.
    quantities = {}
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("Producto inválido")
        try:
            pid = int(it.get("product_id"))
            qty = int(it.get("quantity"))
        except (TypeError, ValueError):
            raise ValueError("Producto o cantidad inválida") from None
        if qty <= 0:
            raise ValueError("Cantidad debe ser mayor a cero")
        quantities[pid] = quantities.get(pid, 0) + qty
        if quantities[pid] > MAX_QTY:
            raise ValueError(f"Máximo {MAX_QTY:,} unidades por producto")
    return quantities


def price_cart(db, quantities, allow_short_stock=False):
    """Busca precios y calcula totales. Devuelve (items, totales_en_centavos, avisos)."""
    resolved_items = []
    subtotal_by_rate = {}
    warnings = []
    for pid, qty in quantities.items():
        product = get_product(db, pid)
        if product is None:
            raise ValueError(f"Producto {pid} no existe")
        if product["stock"] < qty:
            msg = f'No hay suficiente inventario de "{product["name"]}" (disponible: {product["stock"]})'
            if not allow_short_stock:
                raise ValueError(msg)
            warnings.append(msg)
        unit_cents = to_cents(product["price"])
        line_cents = unit_cents * qty
        rate = product["ivu_rate"]
        subtotal_by_rate[rate] = subtotal_by_rate.get(rate, 0) + line_cents
        resolved_items.append(
            {
                "product_id": product["id"],
                "product_name": product["name"],
                "quantity": qty,
                "unit_price": from_cents(unit_cents),
                "line_total": from_cents(line_cents),
            }
        )
    subtotal = sum(subtotal_by_rate.values())
    split = split_ivu(subtotal_by_rate)
    ivu = split["ivu_state"] + split["ivu_municipal"]
    totals = {"subtotal": subtotal, "ivu": ivu, "total": subtotal + ivu, **split}
    return resolved_items, totals, warnings


def record_sale(db, quantities, payment_method, *, ath_reference=None, allow_short_stock=False,
                created_at=None, client_id=None, offline=False, user=None):
    """Guarda la venta y baja el stock. Debe llamarse dentro de BEGIN IMMEDIATE."""
    items, totals, warnings = price_cart(db, quantities, allow_short_stock)
    now = created_at or utc_now_iso()
    user = user or current_user()
    cur = db.execute(
        "INSERT INTO sales (created_at, subtotal, ivu, total, payment_method, ath_reference, user, "
        "taxable, exempt, ivu_state, ivu_municipal, client_id, offline) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            now,
            *(from_cents(totals[k]) for k in ("subtotal", "ivu", "total")),
            payment_method,
            ath_reference,
            user,
            *(from_cents(totals[k]) for k in ("taxable", "exempt", "ivu_state", "ivu_municipal")),
            client_id,
            1 if offline else 0,
        ),
    )
    sale_id = cur.lastrowid
    for it in items:
        db.execute(
            "INSERT INTO sale_items (sale_id, product_id, product_name, quantity, unit_price, line_total) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sale_id, it["product_id"], it["product_name"], it["quantity"], it["unit_price"], it["line_total"]),
        )
        db.execute("UPDATE products SET stock = stock - ? WHERE id = ?", (it["quantity"], it["product_id"]))
    detail = f"#{sale_id} ${from_cents(totals['total']):.2f} {payment_method}"
    if offline:
        detail += " (sin conexión)"
    if warnings:
        detail += " — stock insuficiente: " + "; ".join(warnings)
    db.execute(
        "INSERT INTO audit_log (created_at, user, action, details) VALUES (?, ?, ?, ?)",
        (utc_now_iso(), user, "venta", detail),
    )
    return {
        "id": sale_id,
        "created_at": now,
        "items": items,
        **{k: from_cents(v) for k, v in totals.items()},
        "payment_method": payment_method,
        "ath_reference": ath_reference,
        "user": user,
        "offline": offline,
        "warnings": warnings,
    }


def in_transaction(db, fn):
    """Ejecuta fn() dentro de BEGIN IMMEDIATE; ValueError → 400 con rollback."""
    db.execute("BEGIN IMMEDIATE")
    try:
        result = fn()
        db.execute("COMMIT")
        return result
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


@app.route("/api/sales", methods=["POST"])
def create_sale():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("El cuerpo debe ser un objeto JSON")
    payment_method = data.get("payment_method", "efectivo")
    if payment_method not in PAYMENT_METHODS:
        return error("Método de pago inválido")
    if payment_method == "ath_movil" and ath.enabled():
        return error("Con ATH Móvil real, el cobro se inicia en /api/ath/payments")
    try:
        quantities = parse_cart(data.get("items"))
    except ValueError as exc:
        return error(str(exc))

    # --- Simulación de cobro ATH Móvil (solo si no hay ATH_PUBLIC_TOKEN) ---
    ath_reference = None
    if payment_method == "ath_movil":
        ath_reference = f"ATH-SIM-{uuid.uuid4().hex[:8].upper()}"

    db = get_db()
    try:
        sale = in_transaction(db, lambda: record_sale(db, quantities, payment_method, ath_reference=ath_reference))
    except ValueError as exc:
        return error(str(exc))
    return jsonify(sale), 201


# ------------------------------------------------------- Ventas sin conexión
MAX_OFFLINE_AGE = timedelta(days=7)


@app.route("/api/sales/offline", methods=["POST"])
def sync_offline_sale():
    """Recibe una venta hecha sin conexión.

    Es idempotente por client_id: si el navegador la reenvía, no se duplica.
    Se acepta aunque falte stock (la mercancía ya se entregó) y queda anotado.
    Solo efectivo: ATH Móvil y tarjeta necesitan conexión para cobrar.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("El cuerpo debe ser un objeto JSON")
    client_id = str(data.get("client_id") or "")
    try:
        uuid.UUID(client_id)
    except ValueError:
        return error("client_id inválido")
    if data.get("payment_method", "efectivo") != "efectivo":
        return error("Sin conexión solo se aceptan ventas en efectivo")
    try:
        quantities = parse_cart(data.get("items"))
    except ValueError as exc:
        return error(str(exc))
    try:
        created = datetime.fromisoformat(str(data.get("created_at")).replace("Z", "+00:00"))
    except ValueError:
        return error("Fecha inválida")
    if created.tzinfo is None:
        return error("La fecha debe incluir zona horaria")
    now = datetime.now(timezone.utc)
    if created > now + timedelta(minutes=5) or created < now - MAX_OFFLINE_AGE:
        return error("La fecha de la venta está fuera de rango")
    created_iso = created.astimezone(timezone.utc).replace(tzinfo=None).isoformat()

    db = get_db()

    def run():
        existing = db.execute("SELECT id FROM sales WHERE client_id = ?", (client_id,)).fetchone()
        if existing:
            return {"id": existing["id"], "duplicate": True}
        return record_sale(
            db, quantities, "efectivo", allow_short_stock=True, created_at=created_iso,
            client_id=client_id, offline=True,
        )

    try:
        sale = in_transaction(db, run)
    except ValueError as exc:
        return error(str(exc))
    return jsonify(sale), 200 if sale.get("duplicate") else 201


# ---------------------------------------------------------- ATH Móvil real
ATH_FINAL = {"COMPLETED", "CANCEL", "FAILED"}


@app.route("/api/ath/payments", methods=["POST"])
def ath_start_payment():
    """Crea el cobro en ATH Móvil; el cliente lo aprueba en su teléfono."""
    if not ath.enabled():
        return error("ATH Móvil no está configurado (falta ATH_PUBLIC_TOKEN)")
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("El cuerpo debe ser un objeto JSON")
    phone = "".join(ch for ch in str(data.get("phone") or "") if ch.isdigit())
    if len(phone) == 11 and phone.startswith("1"):
        phone = phone[1:]
    if len(phone) != 10:
        return error("Escribe el teléfono de ATH Móvil del cliente (10 dígitos)")
    try:
        quantities = parse_cart(data.get("items"))
        items, totals, _ = price_cart(get_db(), quantities)
    except ValueError as exc:
        return error(str(exc))
    if not (ath.MIN_TOTAL * 100 <= totals["total"] <= ath.MAX_TOTAL * 100):
        return error(f"ATH Móvil acepta cobros de ${ath.MIN_TOTAL:.2f} a ${ath.MAX_TOTAL:,.2f}")

    try:
        result = ath.create_payment(
            phone=phone, total_cents=totals["total"], subtotal_cents=totals["subtotal"],
            tax_cents=totals["ivu"], items=items, metadata1=BUSINESS_NAME, metadata2=current_user(),
        )
    except ath.ATHError as exc:
        return error(str(exc), 502)

    db = get_db()
    cur = db.execute(
        "INSERT INTO ath_payments (created_at, user, ecommerce_id, auth_token, cart, total, status) "
        "VALUES (?, ?, ?, ?, ?, ?, 'OPEN')",
        (utc_now_iso(), current_user(), result.get("ecommerceId"), result.get("auth_token"),
         json.dumps(quantities), from_cents(totals["total"])),
    )
    audit(db, "ath_cobro_iniciado", f"cobro {cur.lastrowid} ${from_cents(totals['total']):.2f} tel. ***{phone[-4:]}")
    return jsonify({"id": cur.lastrowid, "status": "OPEN", "total": from_cents(totals["total"])}), 201


def _sale_summary(db, sale_id):
    row = db.execute(
        "SELECT id, total, ivu, payment_method, ath_reference FROM sales WHERE id = ?", (sale_id,)
    ).fetchone()
    return dict(row) if row else None


def _get_ath_payment(db, payment_id):
    return db.execute("SELECT * FROM ath_payments WHERE id = ?", (payment_id,)).fetchone()


@app.route("/api/ath/payments/<int:payment_id>", methods=["GET"])
def ath_payment_status(payment_id):
    """Consulta el cobro; si el cliente lo confirmó, lo autoriza y registra la venta."""
    db = get_db()
    pay = _get_ath_payment(db, payment_id)
    if pay is None:
        return error("Cobro no encontrado", 404)
    if pay["status"] in ATH_FINAL:
        return jsonify({"id": pay["id"], "status": pay["status"], "sale_id": pay["sale_id"], "message": pay["message"]})

    try:
        found = ath.find_payment(pay["ecommerce_id"])
        status = found.get("ecommerceStatus", "OPEN")
        reference = found.get("referenceNumber") or None
        if status == "CONFIRM":
            authorized = ath.authorize(pay["auth_token"])
            status = authorized.get("ecommerceStatus", status)
            reference = authorized.get("referenceNumber") or reference
    except ath.ATHError as exc:
        return jsonify({"id": pay["id"], "status": pay["status"], "message": str(exc)})

    if status == "COMPLETED":
        quantities = {int(k): v for k, v in json.loads(pay["cart"]).items()}

        def run():
            # Releer dentro de la transacción: otro worker pudo registrarla ya.
            current = _get_ath_payment(db, payment_id)
            if current["status"] == "COMPLETED":
                return current["sale_id"]
            # El cliente ya pagó: se registra aunque el stock haya cambiado.
            sale = record_sale(db, quantities, "ath_movil", ath_reference=reference,
                               allow_short_stock=True, user=pay["user"])
            db.execute(
                "UPDATE ath_payments SET status = 'COMPLETED', sale_id = ?, reference = ? WHERE id = ?",
                (sale["id"], reference, payment_id),
            )
            return sale["id"]

        sale_id = in_transaction(db, run)
        return jsonify({"id": payment_id, "status": "COMPLETED", "sale_id": sale_id, "reference": reference,
                        "sale": _sale_summary(db, sale_id)})

    if status in ("CANCEL", "FAILED"):
        db.execute("UPDATE ath_payments SET status = ?, message = ? WHERE id = ?",
                   (status, "El cliente canceló o el cobro expiró", payment_id))
        audit(db, "ath_cobro_cancelado", f"cobro {payment_id}")
        return jsonify({"id": payment_id, "status": status, "message": "El cliente canceló o el cobro expiró"})

    return jsonify({"id": payment_id, "status": status})


@app.route("/api/ath/payments/<int:payment_id>/cancel", methods=["POST"])
def ath_cancel(payment_id):
    db = get_db()
    pay = _get_ath_payment(db, payment_id)
    if pay is None:
        return error("Cobro no encontrado", 404)
    if pay["status"] in ATH_FINAL:
        return error("Este cobro ya terminó", 409)
    try:
        ath.cancel_payment(pay["ecommerce_id"])
    except ath.ATHError as exc:
        return error(str(exc), 502)
    db.execute("UPDATE ath_payments SET status = 'CANCEL', message = 'Cancelado en caja' WHERE id = ?", (payment_id,))
    audit(db, "ath_cobro_cancelado", f"cobro {payment_id} (en caja)")
    return jsonify({"ok": True})


@app.route("/api/sales/<int:sale_id>/void", methods=["POST"])
@owner_only
def void_sale(sale_id):
    """Anula una venta: queda en el historial marcada, y el stock se devuelve.

    Si se pagó con ATH Móvil real, primero se le devuelve el dinero al cliente.
    """
    data = request.get_json(silent=True)
    reason = str((data or {}).get("reason") or "").strip() if isinstance(data, dict) else ""
    if not reason:
        return error("Indica el motivo de la anulación")
    if len(reason) > MAX_REASON_LEN:
        return error(f"Motivo máx. {MAX_REASON_LEN} caracteres")

    db = get_db()
    sale = db.execute("SELECT id, voided_at, total, payment_method, ath_reference FROM sales WHERE id = ?",
                      (sale_id,)).fetchone()
    if sale is None:
        return error("Venta no encontrada", 404)
    if sale["voided_at"]:
        return error("Esta venta ya está anulada", 409)

    refunded = ""
    real_ath = sale["payment_method"] == "ath_movil" and sale["ath_reference"] and not sale["ath_reference"].startswith("ATH-SIM-")
    if real_ath:
        if not ath.enabled():
            return error("Esta venta se pagó con ATH Móvil: configura ATH para poder devolver el dinero")
        try:
            ath.refund(sale["ath_reference"], sale["total"], f"Anulación venta {sale_id}")
        except ath.ATHError as exc:
            return error(f"No se pudo devolver el pago en ATH Móvil: {exc}", 502)
        refunded = " (devuelto en ATH Móvil)"

    def run():
        current = db.execute("SELECT voided_at FROM sales WHERE id = ?", (sale_id,)).fetchone()
        if current["voided_at"]:
            raise ValueError("Esta venta ya está anulada")
        for it in db.execute("SELECT product_id, quantity FROM sale_items WHERE sale_id = ?", (sale_id,)).fetchall():
            if it["product_id"] is not None:
                db.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (it["quantity"], it["product_id"]))
        db.execute(
            "UPDATE sales SET voided_at = ?, void_reason = ?, voided_by = ? WHERE id = ?",
            (utc_now_iso(), reason, current_user(), sale_id),
        )
        audit(db, "venta_anulada", f"#{sale_id} ${sale['total']:.2f}{refunded} — {reason}")

    try:
        in_transaction(db, run)
    except ValueError as exc:
        return error(str(exc), 409)
    return jsonify({"ok": True, "refunded": bool(refunded)})


@app.route("/api/sales", methods=["GET"])
@owner_only
def list_sales():
    try:
        limit = int(request.args.get("limit", 20))
    except ValueError:
        return error("limit debe ser un número entero")
    limit = max(1, min(limit, MAX_SALES_LIMIT))

    db = get_db()
    rows = db.execute("SELECT * FROM sales ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    sales = {r["id"]: {**dict(r), "items": []} for r in rows}
    if sales:
        placeholders = ",".join("?" * len(sales))
        for i in db.execute(
            "SELECT sale_id, product_name, quantity, unit_price, line_total FROM sale_items "
            f"WHERE sale_id IN ({placeholders}) ORDER BY id",
            list(sales),
        ):
            item = dict(i)
            sales[item.pop("sale_id")]["items"].append(item)
    return jsonify(list(sales.values()))


# --------------------------------------------------------------- Reportes
def _period_start(period: str) -> str:
    """Inicio del período según la hora local del negocio, en UTC (como se guarda)."""
    local_now = datetime.now(LOCAL_TZ)
    if period == "week":
        start = local_now - timedelta(days=7)
    elif period == "month":
        start = local_now - timedelta(days=30)
    else:  # today
        start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).replace(tzinfo=None).isoformat()


@app.route("/api/reports/summary", methods=["GET"])
@owner_only
def report_summary():
    period = request.args.get("period", "today")
    if period not in {"today", "week", "month"}:
        return error("Período inválido")
    start = _period_start(period)
    db = get_db()
    row = db.execute(
        "SELECT COUNT(*) AS count, COALESCE(SUM(subtotal),0) AS subtotal, "
        "COALESCE(SUM(ivu),0) AS ivu, COALESCE(SUM(total),0) AS total "
        "FROM sales WHERE created_at >= ? AND voided_at IS NULL",
        (start,),
    ).fetchone()
    voided = db.execute(
        "SELECT COUNT(*) AS c FROM sales WHERE created_at >= ? AND voided_at IS NOT NULL", (start,)
    ).fetchone()["c"]

    by_method = db.execute(
        "SELECT payment_method, COUNT(*) AS count, ROUND(COALESCE(SUM(total),0), 2) AS total "
        "FROM sales WHERE created_at >= ? AND voided_at IS NULL GROUP BY payment_method ORDER BY total DESC",
        (start,),
    ).fetchall()

    # Se agrupa por producto (no por nombre) para que renombrar un producto
    # no parta sus ventas en dos; se muestra el nombre actual.
    top_products = db.execute(
        """
        SELECT COALESCE(p.name, MAX(si.product_name)) AS product_name,
               SUM(si.quantity) AS qty, ROUND(SUM(si.line_total), 2) AS revenue
        FROM sale_items si
        JOIN sales s ON s.id = si.sale_id
        LEFT JOIN products p ON p.id = si.product_id
        WHERE s.created_at >= ? AND s.voided_at IS NULL
        GROUP BY COALESCE(CAST(si.product_id AS TEXT), si.product_name)
        ORDER BY revenue DESC
        LIMIT 5
        """,
        (start,),
    ).fetchall()

    return jsonify(
        {
            "period": period,
            "sales_count": row["count"],
            "voided_count": voided,
            "subtotal": round(row["subtotal"], 2),
            "ivu": round(row["ivu"], 2),
            "total": round(row["total"], 2),
            "by_payment_method": [dict(r) for r in by_method],
            "top_products": [dict(r) for r in top_products],
        }
    )


@app.route("/api/reports/low-stock", methods=["GET"])
@owner_only
def report_low_stock():
    db = get_db()
    rows = db.execute(
        f"SELECT {PRODUCT_COLUMNS} FROM products "
        "WHERE active = 1 AND stock <= low_stock_threshold ORDER BY stock ASC"
    ).fetchall()
    return jsonify([dict(r) for r in rows])


def _csv_safe(value):
    """Evita que Excel interprete un texto como fórmula (CSV injection)."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


@app.route("/api/reports/sales.csv", methods=["GET"])
@owner_only
def export_sales_csv():
    period = request.args.get("period", "month")
    if period not in {"today", "week", "month", "all"}:
        return error("Período inválido")
    db = get_db()
    query = "SELECT * FROM sales"
    params = ()
    if period != "all":
        query += " WHERE created_at >= ?"
        params = (_period_start(period),)
    rows = db.execute(query + " ORDER BY id", params).fetchall()

    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(
        ["venta", "fecha_local", "usuario", "metodo_pago", "referencia_ath", "gravable", "exento",
         "ivu_estatal", "ivu_municipal", "ivu_total", "subtotal", "total", "anulada", "anulada_por",
         "motivo_anulacion"]
    )
    for r in rows:
        w.writerow(
            [_csv_safe(v) for v in (
                r["id"], to_local(r["created_at"]).strftime("%Y-%m-%d %H:%M:%S"), r["user"] or "",
                r["payment_method"], r["ath_reference"] or "",
                r["taxable"] if r["taxable"] is not None else r["subtotal"],
                r["exempt"] if r["exempt"] is not None else 0,
                r["ivu_state"] if r["ivu_state"] is not None else "",
                r["ivu_municipal"] if r["ivu_municipal"] is not None else "",
                r["ivu"], r["subtotal"], r["total"], "si" if r["voided_at"] else "no",
                r["voided_by"] or "", r["void_reason"] or "",
            )]
        )
    audit(db, "exportar_csv", period)
    filename = f"ventas-{period}-{datetime.now(LOCAL_TZ):%Y%m%d}.csv"
    # BOM para que Excel abra bien los acentos.
    return Response(
        "\ufeff" + out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/audit", methods=["GET"])
@owner_only
def list_audit():
    try:
        limit = max(1, min(int(request.args.get("limit", 50)), MAX_SALES_LIMIT))
    except ValueError:
        return error("limit debe ser un número entero")
    rows = get_db().execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/backup", methods=["GET"])
@owner_only
def download_backup():
    """Copia consistente de la base de datos, para guardarla fuera del servidor."""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    try:
        dest = sqlite3.connect(tmp.name)
        with dest:
            get_db().backup(dest)
        dest.close()
        audit(get_db(), "backup_descargado")
        data = io.BytesIO(Path(tmp.name).read_bytes())
    finally:
        os.unlink(tmp.name)
    return send_file(
        data,
        mimetype="application/vnd.sqlite3",
        as_attachment=True,
        download_name=f"kaja-{datetime.now(LOCAL_TZ):%Y%m%d-%H%M}.db",
    )


@app.route("/recibo/<int:sale_id>")
def receipt(sale_id):
    db = get_db()
    sale = db.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)).fetchone()
    if sale is None:
        abort(404)
    items = db.execute(
        "SELECT product_name, quantity, unit_price, line_total FROM sale_items WHERE sale_id = ? ORDER BY id",
        (sale_id,),
    ).fetchall()
    return render_template(
        "receipt.html",
        sale=sale,
        items=items,
        when=to_local(sale["created_at"]),
        business_name=BUSINESS_NAME,
        business_address=BUSINESS_ADDRESS,
        merchant_id=MERCHANT_ID,
        payment_label={"ath_movil": "ATH Móvil", "tarjeta": "Tarjeta", "efectivo": "Efectivo"},
    )


# Se ejecuta al importar el módulo (funciona tanto con `python app.py`
# como al servirse vía gunicorn/WSGI, que no pasa por __main__).
init_db()
if not USERS:
    log.warning("POS_USER/POS_PASSWORD no están definidos: la app no pide contraseña.")

if __name__ == "__main__":
    # Modo desarrollo: solo escucha en esta máquina y sin debugger, salvo que
    # se pida explícitamente con HOST=0.0.0.0 o FLASK_DEBUG=1.
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", 5055)),
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
