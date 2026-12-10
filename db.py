"""
Acceso a PostgreSQL para Kaja.

Cada negocio (tenant) solo ve sus propios datos: las tablas de negocio tienen
`negocio_id` y Row-Level Security (RLS) forzada, así que aunque una consulta
olvide filtrar, PostgreSQL no devuelve filas de otro negocio.

La conexión fija el negocio con `set_config('kaja.negocio_id', ...)`. La
consola del creador usa `kaja.consola = 'on'` solo para sus totales.

El resto del código escribe SQL con `?` y `:nombre` (estilo SQLite); este
módulo lo traduce a los parámetros de psycopg.
"""
import os
import re
from pathlib import Path

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg.types.numeric import FloatLoader

# NUMERIC (p. ej. ROUND(...)) llega como float, igual que antes con SQLite.
psycopg.adapters.register_loader("numeric", FloatLoader)

SCHEMA_PATH = Path(__file__).parent / "schema.sql"
_NAMED = re.compile(r"(?<!:):([a-zA-Z_][a-zA-Z0-9_]*)")
_INSERT_TABLE = re.compile(r"^\s*INSERT\s+INTO\s+([a-z_]+)", re.IGNORECASE)
# Tablas sin columna id: no se les agrega RETURNING id.
_NO_ID = {"auth_failures"}


def database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("Falta DATABASE_URL (ej. postgresql://kaja_app:clave@db:5432/kaja)")
    return url


def _translate(sql, params):
    if isinstance(params, dict):
        sql = _NAMED.sub(r"%(\1)s", sql)
    else:
        sql = sql.replace("?", "%s")
    return sql


class Cursor:
    def __init__(self, cur, lastrowid=None):
        self._cur = cur
        self.lastrowid = lastrowid
        self.rowcount = cur.rowcount

    def fetchone(self):
        return self._cur.fetchone() if self._cur.description else None

    def fetchall(self):
        return self._cur.fetchall() if self._cur.description else []

    def __iter__(self):
        return iter(self.fetchall())


class DB:
    """Conexión en autocommit; las transacciones se abren con BEGIN explícito."""

    def __init__(self, url=None):
        self.conn = psycopg.connect(url or database_url(), autocommit=True, row_factory=dict_row)

    def execute(self, sql, params=()):
        stripped = sql.strip().upper()
        if stripped.startswith("BEGIN"):
            sql = "BEGIN"
        lastrowid = None
        m = _INSERT_TABLE.match(sql)
        add_returning = m and m.group(1).lower() not in _NO_ID and "RETURNING" not in stripped
        if add_returning:
            sql = sql.rstrip().rstrip(";") + " RETURNING id"
        cur = self.conn.execute(_translate(sql, params), params or None)
        if add_returning:
            row = cur.fetchone()
            lastrowid = row["id"] if row else None
        return Cursor(cur, lastrowid)

    def executemany(self, sql, seq):
        seq = list(seq)
        if not seq:
            return
        with self.conn.cursor() as cur:
            cur.executemany(_translate(sql, seq[0]), seq)

    @property
    def in_transaction(self):
        return self.conn.info.transaction_status != TransactionStatus.IDLE

    def set_negocio(self, negocio_id):
        self.conn.execute("SELECT set_config('kaja.negocio_id', %s, false)", (str(negocio_id or ""),))

    def set_consola(self, on):
        self.conn.execute("SELECT set_config('kaja.consola', %s, false)", ("on" if on else "off",))

    def close(self):
        self.conn.close()


def init_schema(url=None):
    """Crea o actualiza las tablas. Es seguro correrlo en cada arranque."""
    db = DB(url)
    try:
        # Un candado evita que dos workers de gunicorn migren a la vez.
        db.execute("SELECT pg_advisory_lock(424242)")
        db.conn.execute(SCHEMA_PATH.read_text())
        db.execute("SELECT pg_advisory_unlock(424242)")
    finally:
        db.close()
