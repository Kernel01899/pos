# Cambios de Kaja

Cada cambio que entra a `main` sube la versión en `VERSION` y agrega una
sección aquí. Al mergear, GitHub Actions crea el tag `vX.Y.Z` y el release.

Cómo numerar (X.Y.Z):
- **Z** (0.4.0 → 0.4.1): arreglos y cambios pequeños, sin cambiar cómo se usa.
- **Y** (0.4.1 → 0.5.0): funciones nuevas, o algo que pide pasos al actualizar.
- **X**: se queda en 0 hasta el lanzamiento (fase 5 del plan) y pasa a 1.0.0.

## 0.4.1 — 2026-12-10

- Versiones: archivo `VERSION`, este `CHANGELOG.md`, la versión se ve en la
  app (pie de página), en la Consola y en `/healthz`.
- CI: cada PR debe subir la versión y agregar su sección aquí. Al mergear se
  crean el tag y el release en GitHub (también los de versiones anteriores).

## 0.4.0 — 2026-12-10

Commit: 802ba8af1c34d80c01058763412cc76fa04ffb87 (PR #3)

- Varios negocios en una instalación: PostgreSQL 16 con Row-Level Security
  por negocio; un negocio no puede ver ni escribir datos de otro.
- Login real: usuarios en la base (argon2), sesiones, 2FA opcional, bloqueo
  por IP y por usuario.
- Admin del dueño: datos del recibo, tokens de ATH Móvil por negocio
  (cifrados) y usuarios.
- Consola del creador en `/consola`.
- `manage.py`: crear creador, negocios y usuarios; importar el `kaja.db` viejo.
- Docker Compose con PostgreSQL y backups diarios con `pg_dump`.
- **Al actualizar**: agrega `SECRET_KEY`, `POSTGRES_PASSWORD` y
  `KAJA_DB_PASSWORD` al `.env` e importa los datos (ver README).

## 0.3.0 — 2026-12-10

Commit: db8e400310ee004f08ad85052cb7a8e09043fcef (PR #2)

- Nombre nuevo: Kaja (antes Negocito POS).
- Roles dueño y cajero.
- Ventas en efectivo sin conexión que se envían solas al volver la red.
- Cobro real con ATH Móvil Business y devolución al anular.

## 0.2.0 — 2026-12-10

Commit: 3306401f11bc968d1b91c6bd5e3195dfb819a7bc (PR #1)

- Revisión de código y auditoría de seguridad: ventas en transacción, IVU
  estatal y municipal, recibo imprimible, anulaciones, CSV para el CPA,
  registro de actividad, backups, contraseña con bloqueo, cabeceras de
  seguridad, imagen Docker sin root y pruebas con CI.

## 0.1.0

Commit: 2b5a29483b385b8842306c0e5bf4682dbc0fc843

- Primera versión (Negocito POS): vender, inventario y reportes con IVU.
