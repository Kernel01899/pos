"""
Negocios y usuarios de Kaja: claves, 2FA y alta de cuentas.

Lo usan app.py (login, Admin, Consola) y manage.py (línea de comandos).
"""
import base64
import hashlib
from datetime import datetime, timezone

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken

OWNER, CASHIER, CREATOR = "dueno", "cajero", "creador"
ROLES_NEGOCIO = {OWNER, CASHIER}
ESTADOS = {"activo", "prueba", "suspendido"}
PLANES = {"basico", "pro"}
MIN_PASSWORD_LEN = 8
MAX_USERNAME_LEN = 40

_hasher = PasswordHasher()
# Hash de relleno: se verifica contra él cuando el usuario no existe, para
# que la respuesta tarde lo mismo y no delate qué usuarios existen.
_DUMMY_HASH = _hasher.hash("kaja-usuario-inexistente")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


# ------------------------------------------------------------------ Claves
def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash, password) -> bool:
    try:
        return _hasher.verify(stored_hash or _DUMMY_HASH, password or "") and stored_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash) -> bool:
    return _hasher.check_needs_rehash(stored_hash)


def validate_username(username) -> str:
    username = str(username or "").strip().lower()
    if not username or len(username) > MAX_USERNAME_LEN or not all(c.isalnum() or c in "._-" for c in username):
        raise ValueError(f"Usuario: letras, números, punto o guion (máx. {MAX_USERNAME_LEN})")
    return username


def validate_password(password) -> str:
    password = str(password or "")
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"La clave debe tener al menos {MIN_PASSWORD_LEN} caracteres")
    if len(password) > 200:
        raise ValueError("La clave es demasiado larga")
    return password


# --------------------------------------------------------------------- 2FA
def new_totp_secret() -> str:
    return pyotp.random_base32()


def totp_uri(secret, username) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name="Kaja")


def verify_totp(secret, code) -> bool:
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    return bool(secret) and len(code) == 6 and pyotp.TOTP(secret).verify(code, valid_window=1)


# ----------------------------------------------- Secretos guardados (ATH)
def _fernet(secret_key: str) -> Fernet:
    digest = hashlib.sha256(b"kaja-secretos:" + secret_key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(secret_key, value):
    return _fernet(secret_key).encrypt(value.encode()).decode() if value else None


def decrypt_secret(secret_key, value):
    if not value:
        return ""
    try:
        return _fernet(secret_key).decrypt(value.encode()).decode()
    except InvalidToken:
        # La SECRET_KEY cambió: hay que volver a escribir los tokens en Admin.
        return ""


# ------------------------------------------------------------ Alta de cuentas
EJEMPLO = [
    ("Café con leche", "Bebidas", 3.50, 40, 10),
    ("Pastelillo de guayaba", "Panadería", 2.25, 25, 8),
    ("Agua 16oz", "Bebidas", 1.50, 60, 15),
    ("Empanada de pollo", "Comida", 3.00, 4, 6),
]


def crear_usuario(db, negocio_id, username, password, role):
    """Crea un usuario. Devuelve su id. ValueError si algo no es válido."""
    username = validate_username(username)
    validate_password(password)
    if role not in ROLES_NEGOCIO | {CREATOR}:
        raise ValueError("Rol desconocido: usa dueno o cajero")
    if (role == CREATOR) != (negocio_id is None):
        raise ValueError("Solo el creador va sin negocio")
    if db.execute("SELECT 1 FROM usuarios WHERE username = ?", (username,)).fetchone():
        raise ValueError(f'El usuario "{username}" ya existe')
    cur = db.execute(
        "INSERT INTO usuarios (negocio_id, username, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
        (negocio_id, username, hash_password(password), role, utc_now_iso()),
    )
    return cur.lastrowid


def crear_negocio(db, nombre, *, dueno=None, clave=None, plan="basico", estado="activo",
                  direccion="", registro_comerciante="", ejemplo=False):
    """Crea un negocio (y su dueño si se da usuario y clave). Devuelve el id.

    Debe correrse dentro de una transacción para no dejar un negocio sin dueño.
    """
    nombre = str(nombre or "").strip()
    if not nombre or len(nombre) > 120:
        raise ValueError("El negocio necesita un nombre (máx. 120 caracteres)")
    if plan not in PLANES:
        raise ValueError("Plan desconocido")
    if estado not in ESTADOS:
        raise ValueError("Estado desconocido")
    negocio_id = db.execute(
        "INSERT INTO negocios (nombre, direccion, registro_comerciante, plan, estado, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (nombre, direccion, registro_comerciante, plan, estado, utc_now_iso()),
    ).lastrowid
    if dueno:
        crear_usuario(db, negocio_id, dueno, clave, OWNER)
    if ejemplo:
        db.set_negocio(negocio_id)
        now = utc_now_iso()
        db.executemany(
            "INSERT INTO products (negocio_id, name, category, price, stock, low_stock_threshold, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [(negocio_id, *p, now) for p in EJEMPLO],
        )
        db.set_negocio(None)
    return negocio_id
