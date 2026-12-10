"""
Administración de Kaja desde la línea de comandos.

En Docker:  docker compose exec kaja python manage.py <comando> ...

  migrar                         Crea o actualiza las tablas (la app también lo hace al arrancar).
  crear-creador USUARIO          Tu cuenta de creador (entra a /consola). Pide la clave y activa 2FA.
  crear-negocio NOMBRE --dueno U [--ejemplo]
                                 Un negocio nuevo con su dueño. --ejemplo le pone 4 productos de prueba.
  crear-usuario NEGOCIO_ID USUARIO --rol dueno|cajero
  negocios                       Lista los negocios.
  importar-sqlite RUTA --negocio NOMBRE
                                 Pasa los datos de un kaja.db (o negocito.db) de antes a un negocio
                                 nuevo. Los usuarios de POS_USERS / POS_USER del .env viejo se crean
                                 con sus mismas claves.

Las claves se piden por teclado (o con KAJA_CLAVE para scripts), nunca como argumento.
"""
import argparse
import getpass
import os
import sqlite3
import sys

import cuentas
import db as database


def _clave(prompt="Clave: "):
    if os.environ.get("KAJA_CLAVE"):
        return os.environ["KAJA_CLAVE"]
    clave = getpass.getpass(prompt)
    if clave != getpass.getpass("Repite la clave: "):
        sys.exit("Las claves no coinciden")
    return clave


def _tx(db, fn):
    db.execute("BEGIN")
    try:
        result = fn()
        db.execute("COMMIT")
        return result
    except Exception:
        db.execute("ROLLBACK")
        raise


def cmd_crear_creador(db, args):
    uid = _tx(db, lambda: cuentas.crear_usuario(db, None, args.usuario, _clave(), cuentas.CREATOR))
    secret = cuentas.new_totp_secret()
    db.execute("UPDATE usuarios SET totp_secret = ? WHERE id = ?", (secret, uid))
    print(f"Creador '{args.usuario}' listo. Entra en /login y luego /consola.")
    print("2FA obligatorio: agrega esta cuenta en tu app de autenticación (Google Authenticator, 1Password...):")
    print(f"  Secreto: {secret}")
    print(f"  Enlace:  {cuentas.totp_uri(secret, args.usuario)}")


def cmd_crear_negocio(db, args):
    clave = _clave(f"Clave para el dueño '{args.dueno}': ")
    nid = _tx(db, lambda: cuentas.crear_negocio(
        db, args.nombre, dueno=args.dueno, clave=clave, plan=args.plan, ejemplo=args.ejemplo))
    print(f"Negocio #{nid} '{args.nombre}' creado. El dueño entra con el usuario '{args.dueno}'.")


def cmd_crear_usuario(db, args):
    if db.execute("SELECT 1 FROM negocios WHERE id = ?", (args.negocio_id,)).fetchone() is None:
        sys.exit(f"No existe el negocio #{args.negocio_id}")
    _tx(db, lambda: cuentas.crear_usuario(db, args.negocio_id, args.usuario, _clave(), args.rol))
    print(f"Usuario '{args.usuario}' ({args.rol}) creado en el negocio #{args.negocio_id}.")


def cmd_negocios(db, _args):
    for n in db.execute("SELECT id, nombre, plan, estado FROM negocios ORDER BY id"):
        print(f"#{n['id']:<4} {n['nombre']:<40} {n['plan']:<8} {n['estado']}")


def _usuarios_env():
    """Usuarios del .env de antes (POS_USERS=u:clave:rol,... y POS_USER/POS_PASSWORD)."""
    users = []
    if os.environ.get("POS_USER") and os.environ.get("POS_PASSWORD"):
        users.append((os.environ["POS_USER"], os.environ["POS_PASSWORD"], cuentas.OWNER))
    aliases = {"dueno": cuentas.OWNER, "dueño": cuentas.OWNER, "owner": cuentas.OWNER, "admin": cuentas.OWNER,
               "cajero": cuentas.CASHIER, "cashier": cuentas.CASHIER}
    for entry in filter(None, (p.strip() for p in os.environ.get("POS_USERS", "").split(","))):
        parts = entry.split(":")
        role = aliases.get(parts[2].strip().lower(), cuentas.CASHIER) if len(parts) == 3 else cuentas.OWNER
        if len(parts) >= 2:
            users.append((parts[0], parts[1], role))
    return users


def importar_sqlite(db, ruta, nombre, usuarios=()):
    """Copia productos, ventas y actividad de un SQLite viejo a un negocio nuevo. Devuelve (id, conteos)."""
    src = sqlite3.connect(f"file:{ruta}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def rows(table):
        return [dict(r) for r in src.execute(f"SELECT * FROM {table} ORDER BY id")] if table in tables else []

    def run():
        nid = cuentas.crear_negocio(
            db, nombre, direccion=os.environ.get("BUSINESS_ADDRESS", ""),
            registro_comerciante=os.environ.get("MERCHANT_ID", ""),
        )
        for username, clave, role in usuarios:
            # Las claves del .env viejo pueden ser cortas: se guardan igual para no dejar a nadie fuera.
            db.execute(
                "INSERT INTO usuarios (negocio_id, username, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
                (nid, cuentas.validate_username(username), cuentas.hash_password(clave), role, cuentas.utc_now_iso()),
            )
        db.set_negocio(nid)
        product_ids, sale_ids, counts = {}, {}, {}
        for p in rows("products"):
            product_ids[p["id"]] = db.execute(
                "INSERT INTO products (name, category, price, stock, low_stock_threshold, ivu_rate, active, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (p["name"], p.get("category") or "General", p["price"], p["stock"], p.get("low_stock_threshold", 5),
                 p.get("ivu_rate", 0.115), p.get("active", 1), p["created_at"]),
            ).lastrowid
        for s in rows("sales"):
            sale_ids[s["id"]] = db.execute(
                "INSERT INTO sales (created_at, subtotal, ivu, total, payment_method, ath_reference, usuario, taxable, "
                "exempt, ivu_state, ivu_municipal, voided_at, void_reason, voided_by, client_id, offline) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (s["created_at"], s["subtotal"], s["ivu"], s["total"], s["payment_method"], s.get("ath_reference"),
                 s.get("user"), s.get("taxable"), s.get("exempt"), s.get("ivu_state"), s.get("ivu_municipal"),
                 s.get("voided_at"), s.get("void_reason"), s.get("voided_by"), s.get("client_id"),
                 s.get("offline") or 0),
            ).lastrowid
        for it in rows("sale_items"):
            db.execute(
                "INSERT INTO sale_items (sale_id, product_id, product_name, quantity, unit_price, line_total) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sale_ids[it["sale_id"]], product_ids.get(it["product_id"]), it["product_name"], it["quantity"],
                 it["unit_price"], it["line_total"]),
            )
        for a in rows("audit_log"):
            db.execute("INSERT INTO audit_log (created_at, usuario, action, details) VALUES (?, ?, ?, ?)",
                       (a["created_at"], a["user"], a["action"], a["details"]))
        db.execute("INSERT INTO audit_log (created_at, usuario, action, details) VALUES (?, ?, ?, ?)",
                   (cuentas.utc_now_iso(), "kaja", "importado", f"desde {os.path.basename(ruta)}"))
        counts.update(productos=len(product_ids), ventas=len(sale_ids), usuarios=len(usuarios))
        db.set_negocio(None)
        return nid, counts

    try:
        return _tx(db, run)
    finally:
        src.close()


def cmd_importar_sqlite(db, args):
    if not os.path.exists(args.ruta):
        sys.exit(f"No existe {args.ruta}")
    usuarios = _usuarios_env()
    if not usuarios:
        print("Aviso: no hay POS_USERS ni POS_USER en el entorno; crea el dueño con crear-usuario.")
    nid, counts = importar_sqlite(db, args.ruta, args.negocio, usuarios)
    print(f"Negocio #{nid} '{args.negocio}' importado: {counts['productos']} productos, "
          f"{counts['ventas']} ventas, {counts['usuarios']} usuarios.")
    print("Los números de recibo cambian (ahora los da PostgreSQL); el historial queda completo.")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="manage.py", description="Administración de Kaja")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrar")
    p = sub.add_parser("crear-creador")
    p.add_argument("usuario")
    p = sub.add_parser("crear-negocio")
    p.add_argument("nombre")
    p.add_argument("--dueno", required=True)
    p.add_argument("--plan", default="basico", choices=sorted(cuentas.PLANES))
    p.add_argument("--ejemplo", action="store_true")
    p = sub.add_parser("crear-usuario")
    p.add_argument("negocio_id", type=int)
    p.add_argument("usuario")
    p.add_argument("--rol", default=cuentas.CASHIER, choices=sorted(cuentas.ROLES_NEGOCIO))
    sub.add_parser("negocios")
    p = sub.add_parser("importar-sqlite")
    p.add_argument("ruta")
    p.add_argument("--negocio", required=True)
    args = parser.parse_args(argv)

    database.init_schema()
    if args.cmd == "migrar":
        print("Base de datos al día.")
        return
    db = database.DB()
    try:
        {
            "crear-creador": cmd_crear_creador,
            "crear-negocio": cmd_crear_negocio,
            "crear-usuario": cmd_crear_usuario,
            "negocios": cmd_negocios,
            "importar-sqlite": cmd_importar_sqlite,
        }[args.cmd](db, args)
    except ValueError as exc:
        sys.exit(f"Error: {exc}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
