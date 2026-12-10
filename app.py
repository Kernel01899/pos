"""
Kaja — punto de venta
Punto de venta para micronegocios en Puerto Rico: inventario, ventas con
cálculo automático de IVU, reportes y cobro con ATH Móvil.

Una sola instalación sirve a varios negocios. Cada negocio solo ve sus
datos: PostgreSQL lo garantiza con Row-Level Security (ver schema.sql).
El creador de la plataforma tiene su propia Consola y no ve el detalle
de las ventas de los negocios.
"""
import csv
import functools
import io
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import psycopg
from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

import ath
import cuentas
import db as database
from cuentas import CASHIER, CREATOR, OWNER

# Tasa de IVU por defecto: 11.5% (10.5% estatal + 1% municipal). Cada
# producto puede tener su propia tasa (p. ej. 0 para artículos exentos).
DEFAULT_IVU_RATE = 0.115
# Parte municipal del IVU (1%); el resto de la tasa es la parte estatal.
MUNICIPAL_IVU_RATE = 0.01
# Zona horaria de los negocios: define qué es "hoy" en los reportes.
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

# Bloqueo por fuerza bruta: intentos fallidos por IP o por usuario en esta ventana.
MAX_LOGIN_FAILURES = 10
LOGIN_WINDOW = timedelta(minutes=15)
SESSION_HOURS = int(os.environ.get("SESSION_HOURS", 12))

# Versión de Kaja (ver CHANGELOG.md).
VERSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")
with open(VERSION_FILE, encoding="utf-8") as _f:
    VERSION = _f.read().strip()

SECRET_KEY = os.environ.get("SECRET_KEY", "")
if len(SECRET_KEY) < 32:
    raise RuntimeError(
        "Falta SECRET_KEY (mín. 32 caracteres) en el archivo .env. Genera una con: "
        "python -c \"import secrets; print(secrets.token_urlsafe(48))\""
    )

log = logging.getLogger("kaja")
app = Flask(__name__)
app.config.update(
    SECRET_KEY=SECRET_KEY,
    MAX_CONTENT_LENGTH=256 * 1024,
    SESSION_COOKIE_NAME="kaja_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Pon COOKIE_SECURE=1 cuando Kaja esté detrás de HTTPS.
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=SESSION_HOURS),
)
if os.environ.get("TRUST_PROXY") == "1":
    # Detrás de Caddy/Nginx: usar la IP real del cliente para el bloqueo.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


# ------------------------------------------------------------- Utilidades
utc_now_iso = cuentas.utc_now_iso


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
    return g.cuenta["username"]


def current_role():
    return g.cuenta["role"]


def owner_only(view):
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if current_role() != OWNER:
            return error("Solo el dueño puede hacer esto", 403)
        return view(*args, **kwargs)

    return wrapper


def audit(db, action, details="", user=None):
    db.execute(
        "INSERT INTO audit_log (created_at, usuario, action, details) VALUES (?, ?, ?, ?)",
        (utc_now_iso(), user or current_user(), action, details),
    )


def error(message, status=400, **extra):
    return jsonify({"error": message, **extra}), status


def public_row(row):
    """Fila para la API: sin negocio_id y con "user" (el nombre de antes)."""
    out = dict(row)
    out.pop("negocio_id", None)
    if "usuario" in out:
        out["user"] = out.pop("usuario")
    return out


def json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- DB setup
def get_db():
    if "db" not in g:
        g.db = database.DB()
    return g.db


@app.teardown_appcontext
def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def in_transaction(db, fn):
    """Ejecuta fn() dentro de una transacción; si falla, se deshace todo."""
    db.execute("BEGIN")
    try:
        result = fn()
        db.execute("COMMIT")
        return result
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def negocio():
    """El negocio de la sesión (nombre, datos del recibo, ATH)."""
    if "negocio" not in g:
        g.negocio = get_db().execute("SELECT * FROM negocios WHERE id = ?", (g.cuenta["negocio_id"],)).fetchone()
    return g.negocio


def ath_cuenta():
    n = negocio()
    return ath.Cuenta(
        cuentas.decrypt_secret(SECRET_KEY, n["ath_public_token"]),
        cuentas.decrypt_secret(SECRET_KEY, n["ath_private_token"]),
    )


# ---------------------------------------------------------- Autenticación
# Lo que se puede abrir sin sesión.
PUBLIC_ENDPOINTS = {"healthz", "static", "service_worker", "manifest", "login_page", "api_login"}
# Lo único que el creador usa fuera de su Consola.
CREATOR_ENDPOINTS = {"consola_page", "api_me", "api_logout", "api_password", "api_2fa_setup", "api_2fa_enable",
                     "api_2fa_disable", "consola_negocios", "consola_crear_negocio", "consola_editar_negocio"}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _wants_json():
    return request.path.startswith("/api/")


def _same_origin():
    """Defensa contra CSRF además de SameSite=Lax: si el navegador manda Origin, debe ser este sitio."""
    origin = request.headers.get("Origin")
    if not origin:
        return True
    return urlsplit(origin).netloc == request.host


@app.before_request
def load_session():
    if request.method in UNSAFE_METHODS and not _same_origin():
        return error("Origen no permitido", 403)
    if request.endpoint in PUBLIC_ENDPOINTS or request.endpoint is None:
        return None

    cuenta = None
    uid = session.get("uid")
    if uid:
        cuenta = get_db().execute(
            "SELECT u.id, u.username, u.role, u.negocio_id, u.active, u.session_version, "
            "u.totp_secret IS NOT NULL AS has_2fa, n.estado AS negocio_estado "
            "FROM usuarios u LEFT JOIN negocios n ON n.id = u.negocio_id WHERE u.id = ?",
            (uid,),
        ).fetchone()
        if cuenta is None or not cuenta["active"] or cuenta["session_version"] != session.get("sv"):
            session.clear()
            cuenta = None
    if cuenta is None:
        if _wants_json():
            return error("Inicia sesión", 401)
        return redirect(url_for("login_page"))

    g.cuenta = cuenta
    if cuenta["role"] == CREATOR:
        if request.endpoint not in CREATOR_ENDPOINTS:
            return error("Esto es de los negocios; usa la Consola", 403) if _wants_json() else redirect(url_for("consola_page"))
        return None
    if request.endpoint == "consola_page" or request.path.startswith("/api/consola"):
        return error("Solo el creador de Kaja", 403) if _wants_json() else abort(403)
    if cuenta["negocio_estado"] == "suspendido" and request.endpoint not in ("api_me", "api_logout"):
        msg = "Este negocio está suspendido. Comunícate con Kaja."
        return error(msg, 403) if _wants_json() else Response(msg, 403)
    # Desde aquí, PostgreSQL solo deja ver y escribir datos de este negocio.
    get_db().set_negocio(cuenta["negocio_id"])
    return None


def _recent_failures(db, column, value):
    since = (datetime.now(timezone.utc) - LOGIN_WINDOW).replace(tzinfo=None).isoformat()
    return db.execute(
        f"SELECT COUNT(*) AS c FROM auth_failures WHERE {column} = ? AND created_at >= ?", (value, since)
    ).fetchone()["c"]


def _record_failure(db, ip, username):
    since = (datetime.now(timezone.utc) - LOGIN_WINDOW).replace(tzinfo=None).isoformat()
    db.execute("INSERT INTO auth_failures (ip, username, created_at) VALUES (?, ?, ?)", (ip, username, utc_now_iso()))
    db.execute("DELETE FROM auth_failures WHERE created_at < ?", (since,))


@app.route("/login")
def login_page():
    return render_template("login.html")


@app.route("/api/login", methods=["POST"])
def api_login():
    data = json_body() or {}
    username = str(data.get("username") or "").strip().lower()[:cuentas.MAX_USERNAME_LEN]
    password = str(data.get("password") or "")
    db = get_db()
    ip = request.remote_addr or "?"
    if (_recent_failures(db, "ip", ip) >= MAX_LOGIN_FAILURES
            or _recent_failures(db, "username", username) >= MAX_LOGIN_FAILURES):
        return error("Demasiados intentos. Espera 15 minutos.", 429)

    row = db.execute(
        "SELECT u.*, n.estado AS negocio_estado FROM usuarios u LEFT JOIN negocios n ON n.id = u.negocio_id "
        "WHERE u.username = ?",
        (username,),
    ).fetchone()
    if not cuentas.verify_password(row["password_hash"] if row else None, password) or not row["active"]:
        _record_failure(db, ip, username)
        return error("Usuario o clave incorrecta", 401)
    if row["totp_secret"]:
        if not data.get("code"):
            return error("Escribe el código de 6 dígitos de tu app de autenticación", 401, need_code=True)
        if not cuentas.verify_totp(row["totp_secret"], data.get("code")):
            _record_failure(db, ip, username)
            return error("Código incorrecto", 401, need_code=True)
    if row["negocio_estado"] == "suspendido":
        return error("Este negocio está suspendido. Comunícate con Kaja.", 403)

    if cuentas.needs_rehash(row["password_hash"]):
        db.execute("UPDATE usuarios SET password_hash = ? WHERE id = ?", (cuentas.hash_password(password), row["id"]))
    db.execute("UPDATE usuarios SET last_login = ? WHERE id = ?", (utc_now_iso(), row["id"]))
    db.execute("DELETE FROM auth_failures WHERE ip = ? OR username = ?", (ip, username))
    if row["negocio_id"] is not None:
        db.set_negocio(row["negocio_id"])
        audit(db, "inicio_sesion", f"IP {ip}", user=row["username"])

    session.clear()
    session.permanent = True
    session["uid"] = row["id"]
    session["sv"] = row["session_version"]
    return jsonify({"ok": True, "role": row["role"], "next": "/consola" if row["role"] == CREATOR else "/"})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me")
def api_me():
    c = g.cuenta
    return jsonify({"username": c["username"], "role": c["role"], "negocio_id": c["negocio_id"],
                    "has_2fa": c["has_2fa"]})


def _bump_session(db, user_id):
    """Cierra las otras sesiones del usuario (y mantiene la actual si es suya)."""
    sv = db.execute(
        "UPDATE usuarios SET session_version = session_version + 1 WHERE id = ? RETURNING session_version", (user_id,)
    ).fetchone()["session_version"]
    if session.get("uid") == user_id:
        session["sv"] = sv


@app.route("/api/password", methods=["POST"])
def api_password():
    data = json_body() or {}
    db = get_db()
    row = db.execute("SELECT password_hash FROM usuarios WHERE id = ?", (g.cuenta["id"],)).fetchone()
    if not cuentas.verify_password(row["password_hash"], data.get("current")):
        return error("La clave actual no es correcta", 403)
    try:
        new = cuentas.validate_password(data.get("new"))
    except ValueError as exc:
        return error(str(exc))
    db.execute("UPDATE usuarios SET password_hash = ? WHERE id = ?", (cuentas.hash_password(new), g.cuenta["id"]))
    _bump_session(db, g.cuenta["id"])
    return jsonify({"ok": True})


@app.route("/api/2fa/setup", methods=["POST"])
def api_2fa_setup():
    """Paso 1: genera el secreto. Se guarda solo cuando el usuario confirma un código."""
    secret = cuentas.new_totp_secret()
    session["totp_pending"] = secret
    return jsonify({"secret": secret, "uri": cuentas.totp_uri(secret, current_user())})


@app.route("/api/2fa/enable", methods=["POST"])
def api_2fa_enable():
    secret = session.get("totp_pending")
    if not secret:
        return error("Primero pide un secreto nuevo")
    if not cuentas.verify_totp(secret, (json_body() or {}).get("code")):
        return error("Código incorrecto: revisa la hora del teléfono e intenta otra vez")
    db = get_db()
    db.execute("UPDATE usuarios SET totp_secret = ? WHERE id = ?", (secret, g.cuenta["id"]))
    session.pop("totp_pending", None)
    _bump_session(db, g.cuenta["id"])
    return jsonify({"ok": True})


@app.route("/api/2fa/disable", methods=["POST"])
def api_2fa_disable():
    db = get_db()
    row = db.execute("SELECT password_hash FROM usuarios WHERE id = ?", (g.cuenta["id"],)).fetchone()
    if not cuentas.verify_password(row["password_hash"], (json_body() or {}).get("password")):
        return error("La clave no es correcta", 403)
    db.execute("UPDATE usuarios SET totp_secret = NULL WHERE id = ?", (g.cuenta["id"],))
    _bump_session(db, g.cuenta["id"])
    return jsonify({"ok": True})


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


@app.context_processor
def inject_version():
    return {"kaja_version": VERSION}


@app.errorhandler(413)
def too_large(_e):
    return error("La petición es demasiado grande", 413)


# ------------------------------------------------------------------ Pages
@app.route("/")
def index():
    return render_template("index.html", business_name=negocio()["nombre"])


@app.route("/consola")
def consola_page():
    return render_template("consola.html")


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
    return jsonify({"ok": True, "version": VERSION})


# ---------------------------------------------------- Negocio (Admin dueño)
NEGOCIO_FIELDS = {"nombre": 120, "direccion": 200, "registro_comerciante": 40}


def _negocio_json(n):
    return {
        "id": n["id"], "nombre": n["nombre"], "direccion": n["direccion"],
        "registro_comerciante": n["registro_comerciante"], "plan": n["plan"], "estado": n["estado"],
        "ath_configurado": bool(n["ath_public_token"]), "ath_devoluciones": bool(n["ath_private_token"]),
    }


@app.route("/api/negocio", methods=["GET"])
@owner_only
def get_negocio():
    return jsonify(_negocio_json(negocio()))


@app.route("/api/negocio", methods=["PUT"])
@owner_only
def update_negocio():
    data = json_body()
    if data is None:
        return error("El cuerpo debe ser un objeto JSON")
    db = get_db()
    changes = []
    for field, max_len in NEGOCIO_FIELDS.items():
        if field in data:
            value = str(data[field] or "").strip()
            if len(value) > max_len or (field == "nombre" and not value):
                return error(f"{field}: requerido y máx. {max_len} caracteres")
            db.execute(f"UPDATE negocios SET {field} = ? WHERE id = ?", (value, g.cuenta["negocio_id"]))
            changes.append(field)
    # Tokens de ATH Móvil: se guardan cifrados; "" los borra.
    for field in ("ath_public_token", "ath_private_token"):
        if field in data:
            value = str(data[field] or "").strip()
            if len(value) > 200:
                return error("Token demasiado largo")
            db.execute(f"UPDATE negocios SET {field} = ? WHERE id = ?",
                       (cuentas.encrypt_secret(SECRET_KEY, value), g.cuenta["negocio_id"]))
            changes.append(field)
    g.pop("negocio", None)
    audit(db, "negocio_editado", ", ".join(changes) or "sin cambios")
    return jsonify(_negocio_json(negocio()))


# ---------------------------------------------------- Usuarios (Admin dueño)
@app.route("/api/usuarios", methods=["GET"])
@owner_only
def list_usuarios():
    rows = get_db().execute(
        "SELECT id, username, role, active, last_login, created_at, totp_secret IS NOT NULL AS has_2fa "
        "FROM usuarios WHERE negocio_id = ? ORDER BY username",
        (g.cuenta["negocio_id"],),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/usuarios", methods=["POST"])
@owner_only
def create_usuario():
    data = json_body() or {}
    db = get_db()
    try:
        uid = cuentas.crear_usuario(db, g.cuenta["negocio_id"], data.get("username"), data.get("password"),
                                    data.get("role", CASHIER))
    except ValueError as exc:
        return error(str(exc))
    except psycopg.errors.UniqueViolation:
        return error("Ese usuario ya existe")
    row = db.execute("SELECT id, username, role, active FROM usuarios WHERE id = ?", (uid,)).fetchone()
    audit(db, "usuario_creado", f"{row['username']} ({row['role']})")
    return jsonify(dict(row)), 201


@app.route("/api/usuarios/<int:user_id>", methods=["PUT"])
@owner_only
def update_usuario(user_id):
    data = json_body()
    if data is None:
        return error("El cuerpo debe ser un objeto JSON")
    db = get_db()
    row = db.execute("SELECT * FROM usuarios WHERE id = ? AND negocio_id = ?",
                     (user_id, g.cuenta["negocio_id"])).fetchone()
    if row is None:
        return error("Usuario no encontrado", 404)
    is_me = user_id == g.cuenta["id"]
    changes = []
    if "role" in data and data["role"] != row["role"]:
        if data["role"] not in cuentas.ROLES_NEGOCIO:
            return error("Rol desconocido: usa dueno o cajero")
        if is_me:
            return error("No puedes quitarte el rol de dueño a ti mismo")
        db.execute("UPDATE usuarios SET role = ? WHERE id = ?", (data["role"], user_id))
        changes.append(f"rol {row['role']} → {data['role']}")
    if "active" in data and bool(data["active"]) != bool(row["active"]):
        if is_me:
            return error("No puedes desactivarte a ti mismo")
        db.execute("UPDATE usuarios SET active = ? WHERE id = ?", (1 if data["active"] else 0, user_id))
        changes.append("activado" if data["active"] else "desactivado")
    if data.get("password"):
        try:
            new = cuentas.validate_password(data["password"])
        except ValueError as exc:
            return error(str(exc))
        db.execute("UPDATE usuarios SET password_hash = ? WHERE id = ?", (cuentas.hash_password(new), user_id))
        changes.append("clave cambiada")
    if data.get("reset_2fa"):
        db.execute("UPDATE usuarios SET totp_secret = NULL WHERE id = ?", (user_id,))
        changes.append("2FA quitado")
    if changes:
        _bump_session(db, user_id)  # sus sesiones abiertas se cierran
        audit(db, "usuario_editado", f"{row['username']}: {', '.join(changes)}")
    out = db.execute("SELECT id, username, role, active FROM usuarios WHERE id = ?", (user_id,)).fetchone()
    return jsonify(dict(out))


# ------------------------------------------------------- Consola del creador
@app.route("/api/consola/negocios", methods=["GET"])
def consola_negocios():
    """Lista de negocios con totales. El creador no ve ventas una por una."""
    db = get_db()
    since = (datetime.now(timezone.utc) - timedelta(days=30)).replace(tzinfo=None).isoformat()
    db.set_consola(True)
    try:
        rows = db.execute(
            """
            SELECT n.id, n.nombre, n.plan, n.estado, n.created_at,
                   (SELECT COUNT(*) FROM usuarios u WHERE u.negocio_id = n.id AND u.active = 1) AS usuarios,
                   (SELECT MAX(u.last_login) FROM usuarios u WHERE u.negocio_id = n.id) AS ultimo_login,
                   COUNT(s.id) AS ventas_30d,
                   ROUND(COALESCE(SUM(s.total), 0)::numeric, 2) AS total_30d,
                   (SELECT MAX(s2.created_at) FROM sales s2 WHERE s2.negocio_id = n.id) AS ultima_venta
            FROM negocios n
            LEFT JOIN sales s ON s.negocio_id = n.id AND s.created_at >= ? AND s.voided_at IS NULL
            GROUP BY n.id
            ORDER BY n.nombre
            """,
            (since,),
        ).fetchall()
    finally:
        db.set_consola(False)
    return jsonify([dict(r) for r in rows])


@app.route("/api/consola/negocios", methods=["POST"])
def consola_crear_negocio():
    data = json_body() or {}
    if not data.get("dueno") or not data.get("clave"):
        return error("Indica el usuario y la clave del dueño")
    db = get_db()
    try:
        nid = in_transaction(db, lambda: cuentas.crear_negocio(
            db, data.get("nombre"), dueno=data.get("dueno"), clave=data.get("clave"),
            plan=data.get("plan", "basico"), estado=data.get("estado", "activo"), ejemplo=bool(data.get("ejemplo")),
        ))
    except ValueError as exc:
        return error(str(exc))
    log.info("Negocio %s creado por %s", nid, current_user())
    return jsonify(_negocio_json(db.execute("SELECT * FROM negocios WHERE id = ?", (nid,)).fetchone())), 201


@app.route("/api/consola/negocios/<int:negocio_id>", methods=["PUT"])
def consola_editar_negocio(negocio_id):
    data = json_body() or {}
    db = get_db()
    if db.execute("SELECT 1 FROM negocios WHERE id = ?", (negocio_id,)).fetchone() is None:
        return error("Negocio no encontrado", 404)
    if "estado" in data:
        if data["estado"] not in cuentas.ESTADOS:
            return error("Estado desconocido")
        db.execute("UPDATE negocios SET estado = ? WHERE id = ?", (data["estado"], negocio_id))
    if "plan" in data:
        if data["plan"] not in cuentas.PLANES:
            return error("Plan desconocido")
        db.execute("UPDATE negocios SET plan = ? WHERE id = ?", (data["plan"], negocio_id))
    return jsonify(_negocio_json(db.execute("SELECT * FROM negocios WHERE id = ?", (negocio_id,)).fetchone()))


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


def get_product(db, product_id, for_update=False):
    # FOR UPDATE: dentro de una venta, bloquea la fila para que dos cajas no
    # vendan la misma última unidad.
    return db.execute(
        f"SELECT {PRODUCT_COLUMNS} FROM products WHERE id = ? AND active = 1" + (" FOR UPDATE" if for_update else ""),
        (product_id,),
    ).fetchone()


@app.route("/api/config", methods=["GET"])
def config():
    return jsonify(
        {
            "default_ivu_rate": DEFAULT_IVU_RATE,
            "payment_methods": sorted(PAYMENT_METHODS),
            "business_name": negocio()["nombre"],
            "negocio_id": g.cuenta["negocio_id"],
            "version": VERSION,
            "user": current_user(),
            "role": current_role(),
            "ath_enabled": ath_cuenta().enabled,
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
        product = get_product(db, pid, for_update=db.in_transaction)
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
    """Guarda la venta y baja el stock. Debe llamarse dentro de in_transaction()."""
    items, totals, warnings = price_cart(db, quantities, allow_short_stock)
    now = created_at or utc_now_iso()
    user = user or current_user()
    cur = db.execute(
        "INSERT INTO sales (created_at, subtotal, ivu, total, payment_method, ath_reference, usuario, "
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
    audit(db, "venta", detail, user=user)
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


@app.route("/api/sales", methods=["POST"])
def create_sale():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("El cuerpo debe ser un objeto JSON")
    payment_method = data.get("payment_method", "efectivo")
    if payment_method not in PAYMENT_METHODS:
        return error("Método de pago inválido")
    if payment_method == "ath_movil" and ath_cuenta().enabled:
        return error("Con ATH Móvil real, el cobro se inicia en /api/ath/payments")
    try:
        quantities = parse_cart(data.get("items"))
    except ValueError as exc:
        return error(str(exc))

    # --- Simulación de cobro ATH Móvil (si el negocio no puso sus tokens) ---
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

    def existing():
        row = db.execute("SELECT id FROM sales WHERE client_id = ?", (client_id,)).fetchone()
        return {"id": row["id"], "duplicate": True} if row else None

    def run():
        return existing() or record_sale(
            db, quantities, "efectivo", allow_short_stock=True, created_at=created_iso,
            client_id=client_id, offline=True,
        )

    try:
        sale = in_transaction(db, run)
    except ValueError as exc:
        return error(str(exc))
    except psycopg.errors.UniqueViolation:
        # Llegó dos veces a la vez: la otra petición ya la guardó.
        sale = existing()
    return jsonify(sale), 200 if sale.get("duplicate") else 201


# ---------------------------------------------------------- ATH Móvil real
ATH_FINAL = {"COMPLETED", "CANCEL", "FAILED"}


@app.route("/api/ath/payments", methods=["POST"])
def ath_start_payment():
    """Crea el cobro en ATH Móvil; el cliente lo aprueba en su teléfono."""
    cuenta = ath_cuenta()
    if not cuenta.enabled:
        return error("ATH Móvil no está configurado: el dueño pone los tokens en Admin")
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
        result = cuenta.create_payment(
            phone=phone, total_cents=totals["total"], subtotal_cents=totals["subtotal"],
            tax_cents=totals["ivu"], items=items, metadata1=negocio()["nombre"], metadata2=current_user(),
        )
    except ath.ATHError as exc:
        return error(str(exc), 502)

    db = get_db()
    cur = db.execute(
        "INSERT INTO ath_payments (created_at, usuario, ecommerce_id, auth_token, cart, total, status) "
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


def _get_ath_payment(db, payment_id, for_update=False):
    return db.execute(
        "SELECT * FROM ath_payments WHERE id = ?" + (" FOR UPDATE" if for_update else ""), (payment_id,)
    ).fetchone()


@app.route("/api/ath/payments/<int:payment_id>", methods=["GET"])
def ath_payment_status(payment_id):
    """Consulta el cobro; si el cliente lo confirmó, lo autoriza y registra la venta."""
    db = get_db()
    pay = _get_ath_payment(db, payment_id)
    if pay is None:
        return error("Cobro no encontrado", 404)
    if pay["status"] in ATH_FINAL:
        return jsonify({"id": pay["id"], "status": pay["status"], "sale_id": pay["sale_id"], "message": pay["message"]})

    cuenta = ath_cuenta()
    try:
        found = cuenta.find_payment(pay["ecommerce_id"])
        status = found.get("ecommerceStatus", "OPEN")
        reference = found.get("referenceNumber") or None
        if status == "CONFIRM":
            authorized = cuenta.authorize(pay["auth_token"])
            status = authorized.get("ecommerceStatus", status)
            reference = authorized.get("referenceNumber") or reference
    except ath.ATHError as exc:
        return jsonify({"id": pay["id"], "status": pay["status"], "message": str(exc)})

    if status == "COMPLETED":
        quantities = {int(k): v for k, v in json.loads(pay["cart"]).items()}

        def run():
            # Releer con candado: otro worker pudo registrarla ya.
            current = _get_ath_payment(db, payment_id, for_update=True)
            if current["status"] == "COMPLETED":
                return current["sale_id"]
            # El cliente ya pagó: se registra aunque el stock haya cambiado.
            sale = record_sale(db, quantities, "ath_movil", ath_reference=reference,
                               allow_short_stock=True, user=pay["usuario"])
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
        ath_cuenta().cancel_payment(pay["ecommerce_id"])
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
        cuenta = ath_cuenta()
        if not cuenta.enabled:
            return error("Esta venta se pagó con ATH Móvil: configura ATH para poder devolver el dinero")
        try:
            cuenta.refund(sale["ath_reference"], sale["total"], f"Anulación venta {sale_id}")
        except ath.ATHError as exc:
            return error(f"No se pudo devolver el pago en ATH Móvil: {exc}", 502)
        refunded = " (devuelto en ATH Móvil)"

    def run():
        current = db.execute("SELECT voided_at FROM sales WHERE id = ? FOR UPDATE", (sale_id,)).fetchone()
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
    sales = {r["id"]: {**public_row(r), "items": []} for r in rows}
    if sales:
        for i in db.execute(
            "SELECT sale_id, product_name, quantity, unit_price, line_total FROM sale_items "
            "WHERE sale_id = ANY(?) ORDER BY id",
            (list(sales),),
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
        "SELECT payment_method, COUNT(*) AS count, ROUND(COALESCE(SUM(total),0)::numeric, 2) AS total "
        "FROM sales WHERE created_at >= ? AND voided_at IS NULL GROUP BY payment_method ORDER BY total DESC",
        (start,),
    ).fetchall()

    # Se agrupa por producto (no por nombre) para que renombrar un producto
    # no parta sus ventas en dos; se muestra el nombre actual.
    top_products = db.execute(
        """
        SELECT COALESCE(MAX(p.name), MAX(si.product_name)) AS product_name,
               SUM(si.quantity) AS qty, ROUND(SUM(si.line_total)::numeric, 2) AS revenue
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
                r["id"], to_local(r["created_at"]).strftime("%Y-%m-%d %H:%M:%S"), r["usuario"] or "",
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
    return jsonify([public_row(r) for r in rows])


@app.route("/api/backup", methods=["GET"])
@owner_only
def download_backup():
    """Todos los datos de este negocio en un archivo JSON, para guardarlo fuera del servidor.

    La copia completa del servidor (todos los negocios) la hace el servicio
    "backup" de Docker Compose con pg_dump.
    """
    db = get_db()
    data = {"kaja_export": 1, "exported_at": utc_now_iso(), "negocio": _negocio_json(negocio())}
    for table in ("products", "sales", "sale_items", "audit_log"):
        # RLS: solo salen las filas de este negocio.
        data[table] = [public_row(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()]
    audit(db, "backup_descargado")
    return Response(
        json.dumps(data, ensure_ascii=False, indent=1),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="kaja-{datetime.now(LOCAL_TZ):%Y%m%d-%H%M}.json"'},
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
    n = negocio()
    return render_template(
        "receipt.html",
        sale=public_row(sale),
        items=items,
        when=to_local(sale["created_at"]),
        business_name=n["nombre"],
        business_address=n["direccion"],
        merchant_id=n["registro_comerciante"],
        payment_label={"ath_movil": "ATH Móvil", "tarjeta": "Tarjeta", "efectivo": "Efectivo"},
    )


# Se ejecuta al importar el módulo (funciona tanto con `python app.py`
# como al servirse vía gunicorn/WSGI, que no pasa por __main__).
database.init_schema()

if __name__ == "__main__":
    # Modo desarrollo: solo escucha en esta máquina y sin debugger, salvo que
    # se pida explícitamente con HOST=0.0.0.0 o FLASK_DEBUG=1.
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", 5055)),
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
