# Kaja — Punto de venta

Punto de venta ligero para micronegocios en Puerto Rico. Resuelve lo que
ATH Móvil Business, Clover y Square **no** hacen bien para negocios pequeños:
inventario, cálculo automático de IVU, y reportes simples — construido para
integrarse con el pago que el cliente ya usa (ATH Móvil), no para competir
con él.

## Qué incluye este prototipo

- **Vender**: catálogo táctil, carrito, cálculo automático de IVU (11.5% por
  defecto, configurable por producto; 0% para artículos exentos),
  checkout con 3 métodos de pago (ATH Móvil simulado, tarjeta, efectivo).
- **Inventario**: agregar/editar/archivar productos, alertas de stock bajo.
  Eliminar un producto lo archiva: deja de aparecer, pero su historial de
  ventas se conserva.
- **Reportes**: ventas por período (hoy / 7 días / 30 días), desglose por
  método de pago, productos más vendidos, inventario bajo. "Hoy" se calcula
  en la hora de Puerto Rico (configurable con `APP_TZ`). Ventas recientes,
  exportación a CSV para el CPA y registro de actividad (quién hizo qué).
- **Recibo** imprimible (80 mm) en `/recibo/<id>` con nombre y número de
  registro del comerciante, gravable/exento e IVU estatal y municipal por
  separado.
- **Anular ventas**: con motivo obligatorio; la venta queda en el historial
  marcada como anulada, devuelve el stock y no cuenta en los reportes.
- **Varios negocios en una sola instalación**: cada negocio solo ve sus
  datos. PostgreSQL lo garantiza con Row-Level Security, así que ni un error
  en una consulta deja ver datos de otro negocio.
- **Login real**: usuarios guardados en la base de datos con claves cifradas
  (argon2), sesión que dura `SESSION_HOURS`, botón Salir y verificación en
  dos pasos (código del teléfono) opcional. Tras 10 intentos fallidos en 15
  minutos se bloquea esa IP y ese usuario.
- **Usuarios y roles**: el **dueño** puede todo y maneja sus usuarios en
  Admin; el **cajero** solo vende y ve recibos (no ve Inventario, Reportes ni
  Admin). Desactivar a alguien o cambiarle la clave cierra sus sesiones
  abiertas. Cada venta y cambio queda registrado con el usuario que lo hizo.
- **Consola del creador** (`/consola`): crear negocios con su dueño,
  suspenderlos o reactivarlos, y ver totales de 30 días. El creador no ve las
  ventas una por una ni entra a los datos de los negocios.
- **Sin conexión (apagones)**: si se cae la red, las ventas en **efectivo**
  se guardan en el navegador y se envían solas al volver la conexión (sin
  duplicarse, con su hora original). Con HTTPS, la app además abre sin
  conexión (service worker) y se puede instalar en la tablet como app.
- **ATH Móvil real** (opcional): con los tokens de ATH Business, el cobro le
  llega al teléfono del cliente, la caja espera su aprobación y registra la
  venta. Anular una venta pagada con ATH devuelve el dinero.
- **Backups**: copia diaria de todos los negocios (servicio `backup` en
  Docker, con `pg_dump`) y botón "Descargar backup" en Reportes para que cada
  dueño baje sus propios datos (JSON).

## ATH Móvil

Sin configurar, el cobro con ATH Móvil es **simulado** (referencia
`ATH-SIM-XXXXXXXX`), útil para probar.

Para cobrar de verdad cada negocio necesita su cuenta de **ATH Business**.
En su app, en Configuración → Integración, están el token público y el
privado (el privado hace falta para devolver dinero al anular). El dueño los
pone en **Admin → Negocio**; se guardan cifrados con `SECRET_KEY`.

Flujo en caja: eliges ATH Móvil, escribes el teléfono del cliente y pulsas
Cobrar. Al cliente le llega la solicitud en ATH Móvil; cuando la acepta, la
caja la autoriza y registra la venta. Límites de ATH: $1.00 a $1,500.00 por
cobro. Usa la [API oficial "Payment Button"](https://github.com/evertec/ATHM-Payment-Button-API)
(código en `ath.py`). **Pruébalo con un cobro pequeño antes de usarlo con
clientes**: esta integración se probó contra la documentación, no contra una
cuenta real.

ATH Móvil es una marca de Evertec. Este proyecto no está afiliado a Evertec.

## Cumplimiento con Hacienda (léelo antes de usarlo en un negocio)

Esto no es asesoría legal ni contributiva; confírmalo con un CPA.

- **Terminal fiscal**: los comerciantes con más de $125,000 en ventas el año
  anterior deben tener en cada punto de venta una terminal fiscal conectada a
  un procesador certificado por Hacienda (Reglamento 8049, DA 15-20). Esta app
  **no está certificada como terminal fiscal**: para esos negocios solo sirve
  como inventario y reportes, junto a su terminal fiscal.
- **IVU reducido de 7% en alimentos preparados**: solo lo pueden cobrar
  negocios con el Certificado de Negocio Autorizado (DA 19-03), que exige
  terminal fiscal aunque vendan menos de $125,000. Configura la tasa en cada
  producto (11.5% normal, 7% con certificado, 0% exento).
- **Recibo**: el dueño llena el nombre, la dirección y el número de Registro
  de Comerciante en Admin → Negocio para que salgan en el recibo.
- **Registros**: nunca se borran ventas (solo se anulan con motivo). Guarda
  los backups y los CSV fuera del servidor por los años que te indique tu CPA.

## Cómo correrlo en tu servidor (Docker)

```bash
cd pos
cp .env.example .env
# Llena SECRET_KEY, POSTGRES_PASSWORD y KAJA_DB_PASSWORD. Genera cada una con:
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
docker compose up -d --build
```

Esto levanta tres servicios:

- `db`: PostgreSQL 16 (volumen `kaja_pg`, sin puerto abierto hacia fuera).
  La primera vez crea el rol `kaja_app`, que no es superusuario: así
  PostgreSQL le aplica el aislamiento entre negocios.
- `kaja`: la app con gunicorn en el puerto 5055. Crea o actualiza las tablas
  sola al arrancar.
- `backup`: copia diaria de la base de datos completa en el volumen
  `kaja_backups` (las últimas `BACKUP_KEEP`).

### Primeros pasos

```bash
# 1. Tu cuenta de creador. Pide la clave y te da el código para el 2FA (obligatorio).
docker compose exec kaja python manage.py crear-creador TU_USUARIO

# 2. Un negocio con su dueño (o créalo desde /consola).
docker compose exec kaja python manage.py crear-negocio "Colmado Ana" --dueno ana
```

Entra en `http://TU_SERVIDOR:5055/login`. El creador va a `/consola`; el
dueño entra a la caja y en **Admin** agrega a sus cajeros, llena los datos
del recibo y pone sus tokens de ATH Móvil.

Otros comandos: `manage.py negocios` (lista), `manage.py crear-usuario
NEGOCIO_ID USUARIO --rol cajero`. Las claves se piden por teclado.

### Si ya usabas la versión anterior (un solo negocio, `kaja.db`)

Los datos de antes siguen en el volumen `negocito_data`. Agrega a tu `.env`
viejo (el que tenía `POS_USERS`) las tres claves nuevas: `SECRET_KEY`,
`POSTGRES_PASSWORD` y `KAJA_DB_PASSWORD`. Luego impórtalos a un negocio
nuevo (si tu archivo todavía se llama `negocito.db`, usa ese nombre):

```bash
docker compose up -d --build --remove-orphans
docker compose exec kaja python manage.py importar-sqlite /app/data/kaja.db --negocio "Mi Negocio"
```

Pasa productos, ventas, anulaciones y actividad, y crea los usuarios de
`POS_USERS`/`POS_USER` con sus mismas claves (cámbialas luego en Admin). Los
números de recibo cambian; el historial queda completo. Después puedes
quitar `POS_USERS`, `BUSINESS_*`, `MERCHANT_ID` y `ATH_*` del `.env`.

Comandos útiles:

```bash
docker compose logs -f        # ver logs en vivo
docker compose down           # detener (los datos persisten en los volúmenes)
docker compose up -d --build  # reconstruir tras cambios en el código
```

### HTTPS

Fuera de tu red local usa HTTPS. Lo más fácil es
[Caddy](https://caddyserver.com/) en el mismo servidor, con
`POS_BIND=127.0.0.1`, `TRUST_PROXY=1` y `COOKIE_SECURE=1` en `.env`, y este
`Caddyfile`:

```
caja.tudominio.com {
    reverse_proxy 127.0.0.1:5055
}
```

### Backups

El servicio `backup` guarda una copia diaria de todos los negocios en el
volumen `kaja_backups`. Para sacarlas del servidor y para restaurar:

```bash
docker compose cp backup:/backups ./backups
docker compose exec -T db pg_restore -U postgres --clean --if-exists -d kaja < backups/kaja-AAAAMMDD-HHMMSS.dump
```

Cada dueño también puede bajar sus datos desde Reportes → "Descargar backup".

### Variables de entorno

| Variable | Default | Para qué |
| --- | --- | --- |
| `SECRET_KEY` | — (obligatoria) | Firma las sesiones y cifra los tokens de ATH |
| `POSTGRES_PASSWORD`, `KAJA_DB_PASSWORD` | — (obligatorias) | Claves de PostgreSQL |
| `DATABASE_URL` | la pone compose | Conexión de la app a PostgreSQL |
| `COOKIE_SECURE` | `0` | `1` cuando hay HTTPS |
| `SESSION_HOURS` | `12` | Duración de la sesión |
| `APP_TZ` | `America/Puerto_Rico` | Zona horaria de los reportes |
| `TRUST_PROXY` | `0` | `1` detrás de Caddy/Nginx |
| `POS_BIND` | `0.0.0.0` | Interfaz donde Docker publica el puerto |
| `BACKUP_KEEP`, `BACKUP_INTERVAL_HOURS` | `30`, `24` | Backups automáticos |

## Versiones

La versión actual está en `VERSION` y se ve en el pie de la app, en la
Consola y en `/healthz`. Lo que cambió en cada una está en
[`CHANGELOG.md`](CHANGELOG.md). Cada PR tiene que subir la versión y agregar
su sección (el CI lo revisa); al mergear, GitHub crea el tag `vX.Y.Z` y el
release. Para instalar una versión exacta: `git checkout v0.4.0`.

## Tests

Las pruebas necesitan un PostgreSQL (cada prueba crea y borra su propia base
de datos). `TEST_ADMIN_DATABASE_URL` apunta a un superusuario:

```bash
docker run -d --name kaja-test-pg -e POSTGRES_HOST_AUTH_METHOD=trust -p 5433:5432 postgres:16-alpine
pip install -r requirements-dev.txt
TEST_ADMIN_DATABASE_URL=postgresql://postgres@127.0.0.1:5433/postgres pytest
```

**Antes de exponerlo a internet real**: usa HTTPS (ver arriba), activa la
verificación en dos pasos para los dueños y usa claves largas.

## Stack

- Backend: Flask + PostgreSQL 16 (psycopg 3) con Row-Level Security por
  negocio (`schema.sql`, `db.py`)
- Cuentas: argon2 para claves, TOTP para 2FA, sesiones firmadas (`cuentas.py`)
- Servidor de producción: gunicorn (2 workers)
- Frontend: HTML/CSS/JS vanilla, sin build step, mobile-first
- Sin dependencias externas de pago (todo corre localmente)

## Siguientes pasos sugeridos

1. Probar ATH Móvil con una cuenta real de ATH Business.
2. Cobro con tarjeta integrado (hoy "Tarjeta" solo registra el método).
3. Vincular tablets por código (hoy cada caja entra con usuario y clave) y
   facturación de planes en la Consola.
4. Certificación como terminal fiscal o integración con un procesador
   certificado por Hacienda.
