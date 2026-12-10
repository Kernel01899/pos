"""
Negocito POS — Prototipo funcional
Punto de venta ligero para micronegocios en Puerto Rico: inventario,
ventas con cálculo automático de IVU, reportes, y un flujo simulado de
cobro vía "ATH Móvil" (mock — en producción se conectaría a la API real
de ATH Business en vez de competir con ella).
"""
import hmac
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, Response, g, jsonify, render_template, request

APP_DIR = Path(__file__).parent
# DB_DIR permite montar un volumen de Docker (o cualquier disco persistente)
# separado del código, para que los datos sobrevivan a un rebuild/redeploy.
DB_DIR = Path(os.environ.get("DB_DIR", APP_DIR))
DB_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DB_DIR / "negocito.db"

# Tasa de IVU por defecto: 11.5% (10.5% estatal + 1% municipal). Cada
# producto puede tener su propia tasa (p. ej. 0 para artículos exentos).
DEFAULT_IVU_RATE = 0.115
# Zona horaria del negocio: define qué es "hoy" en los reportes.
LOCAL_TZ = ZoneInfo(os.environ.get("APP_TZ", "America/Puerto_Rico"))

PAYMENT_METHODS = {"ath_movil", "tarjeta", "efectivo"}
MAX_SALES_LIMIT = 200

# Autenticación básica opcional: si POS_USER y POS_PASSWORD están definidos,
# toda la app (páginas y API) pide usuario y contraseña.
POS_USER = os.environ.get("POS_USER")
POS_PASSWORD = os.environ.get("POS_PASSWORD")

log = logging.getLogger("negocito")
app = Flask(__name__)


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


def init_db():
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
        """
    )

    # Migraciones simples para bases de datos creadas con versiones anteriores.
    db.execute("BEGIN IMMEDIATE")
    cols = _columns(db, "products")
    if "ivu_rate" not in cols:
        db.execute(f"ALTER TABLE products ADD COLUMN ivu_rate REAL NOT NULL DEFAULT {DEFAULT_IVU_RATE}")
    if "active" not in cols:
        db.execute("ALTER TABLE products ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
    db.execute("CREATE INDEX IF NOT EXISTS idx_sales_created_at ON sales(created_at)")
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
@app.before_request
def require_auth():
    if not (POS_USER and POS_PASSWORD) or request.endpoint == "healthz":
        return None
    auth = request.authorization
    if (
        auth
        and auth.type == "basic"
        and hmac.compare_digest(auth.username or "", POS_USER)
        and hmac.compare_digest(auth.password or "", POS_PASSWORD)
    ):
        return None
    return Response(
        "Autenticación requerida", 401, {"WWW-Authenticate": 'Basic realm="Negocito POS"'}
    )


# ------------------------------------------------------------------ Pages
@app.route("/")
def index():
    return render_template("index.html")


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
    return jsonify({"default_ivu_rate": DEFAULT_IVU_RATE, "payment_methods": sorted(PAYMENT_METHODS)})


@app.route("/api/products", methods=["GET"])
def list_products():
    db = get_db()
    rows = db.execute(f"SELECT {PRODUCT_COLUMNS} FROM products WHERE active = 1 ORDER BY name").fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/products", methods=["POST"])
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
    return jsonify(dict(get_product(db, cur.lastrowid))), 201


@app.route("/api/products/<int:product_id>", methods=["PUT"])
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
    return jsonify(dict(get_product(db, product_id)))


@app.route("/api/products/<int:product_id>", methods=["DELETE"])
def delete_product(product_id):
    # Se archiva en vez de borrar, para conservar el historial de ventas.
    db = get_db()
    cur = db.execute("UPDATE products SET active = 0 WHERE id = ? AND active = 1", (product_id,))
    if cur.rowcount == 0:
        return error("Producto no encontrado", 404)
    return jsonify({"ok": True})


# ------------------------------------------------------------------ Venta
@app.route("/api/sales", methods=["POST"])
def create_sale():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("El cuerpo debe ser un objeto JSON")
    items = data.get("items") or []
    payment_method = data.get("payment_method", "efectivo")

    if payment_method not in PAYMENT_METHODS:
        return error("Método de pago inválido")
    if not isinstance(items, list) or not items:
        return error("La venta necesita al menos un producto")

    # Agrupar por producto: si el mismo producto aparece en varias líneas,
    # el stock se valida contra la cantidad total.
    quantities = {}
    for it in items:
        if not isinstance(it, dict):
            return error("Producto inválido")
        try:
            pid = int(it.get("product_id"))
            qty = int(it.get("quantity"))
        except (TypeError, ValueError):
            return error("Producto o cantidad inválida")
        if qty <= 0:
            return error("Cantidad debe ser mayor a cero")
        quantities[pid] = quantities.get(pid, 0) + qty

    db = get_db()
    # BEGIN IMMEDIATE bloquea escrituras de otros workers hasta el COMMIT,
    # así dos ventas simultáneas no pueden vender el mismo stock.
    db.execute("BEGIN IMMEDIATE")
    try:
        resolved_items = []
        subtotal_by_rate = {}
        for pid, qty in quantities.items():
            product = get_product(db, pid)
            if product is None:
                db.execute("ROLLBACK")
                return error(f"Producto {pid} no existe")
            if product["stock"] < qty:
                db.execute("ROLLBACK")
                return error(
                    f'No hay suficiente inventario de "{product["name"]}" (disponible: {product["stock"]})'
                )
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

        subtotal_cents = sum(subtotal_by_rate.values())
        ivu_cents = sum(tax_cents(sub, rate) for rate, sub in subtotal_by_rate.items())
        total_cents = subtotal_cents + ivu_cents

        # --- Simulación de cobro ATH Móvil ---
        # En producción esto llamaría a la API real de ATH Business para generar
        # el cobro (pATH) y confirmar el pago. Aquí generamos una referencia mock
        # para demostrar el flujo sin credenciales reales.
        ath_reference = None
        if payment_method == "ath_movil":
            ath_reference = f"ATH-SIM-{uuid.uuid4().hex[:8].upper()}"

        now = utc_now_iso()
        cur = db.execute(
            "INSERT INTO sales (created_at, subtotal, ivu, total, payment_method, ath_reference) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                now,
                from_cents(subtotal_cents),
                from_cents(ivu_cents),
                from_cents(total_cents),
                payment_method,
                ath_reference,
            ),
        )
        sale_id = cur.lastrowid

        for it in resolved_items:
            db.execute(
                "INSERT INTO sale_items (sale_id, product_id, product_name, quantity, unit_price, line_total) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sale_id, it["product_id"], it["product_name"], it["quantity"], it["unit_price"], it["line_total"]),
            )
            db.execute(
                "UPDATE products SET stock = stock - ? WHERE id = ?",
                (it["quantity"], it["product_id"]),
            )
        db.execute("COMMIT")
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise

    return jsonify(
        {
            "id": sale_id,
            "created_at": now,
            "items": resolved_items,
            "subtotal": from_cents(subtotal_cents),
            "ivu": from_cents(ivu_cents),
            "total": from_cents(total_cents),
            "payment_method": payment_method,
            "ath_reference": ath_reference,
        }
    ), 201


@app.route("/api/sales", methods=["GET"])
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
def report_summary():
    period = request.args.get("period", "today")
    if period not in {"today", "week", "month"}:
        return error("Período inválido")
    start = _period_start(period)
    db = get_db()
    row = db.execute(
        "SELECT COUNT(*) AS count, COALESCE(SUM(subtotal),0) AS subtotal, "
        "COALESCE(SUM(ivu),0) AS ivu, COALESCE(SUM(total),0) AS total "
        "FROM sales WHERE created_at >= ?",
        (start,),
    ).fetchone()

    by_method = db.execute(
        "SELECT payment_method, COUNT(*) AS count, ROUND(COALESCE(SUM(total),0), 2) AS total "
        "FROM sales WHERE created_at >= ? GROUP BY payment_method ORDER BY total DESC",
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
        WHERE s.created_at >= ?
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
            "subtotal": round(row["subtotal"], 2),
            "ivu": round(row["ivu"], 2),
            "total": round(row["total"], 2),
            "by_payment_method": [dict(r) for r in by_method],
            "top_products": [dict(r) for r in top_products],
        }
    )


@app.route("/api/reports/low-stock", methods=["GET"])
def report_low_stock():
    db = get_db()
    rows = db.execute(
        f"SELECT {PRODUCT_COLUMNS} FROM products "
        "WHERE active = 1 AND stock <= low_stock_threshold ORDER BY stock ASC"
    ).fetchall()
    return jsonify([dict(r) for r in rows])


# Se ejecuta al importar el módulo (funciona tanto con `python app.py`
# como al servirse vía gunicorn/WSGI, que no pasa por __main__).
init_db()
if not (POS_USER and POS_PASSWORD):
    log.warning("POS_USER/POS_PASSWORD no están definidos: la app no pide contraseña.")

if __name__ == "__main__":
    # Modo desarrollo: solo escucha en esta máquina y sin debugger, salvo que
    # se pida explícitamente con HOST=0.0.0.0 o FLASK_DEBUG=1.
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", 5055)),
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
