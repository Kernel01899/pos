# Negocito POS — Prototipo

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
- **Usuarios**: varios usuarios con contraseña; cada venta y cambio queda
  registrado con el usuario que lo hizo.
- **Backups**: copia diaria automática (servicio `backup` en Docker) y botón
  "Descargar backup" en Reportes.

## Nota sobre "ATH Móvil"

El botón de pago con ATH Móvil genera una **referencia simulada**
(`ATH-SIM-XXXXXXXX`). No hay integración real con la API de ATH Business —
eso requeriría credenciales de comerciante reales. En una versión de
producción, ese punto del código (`create_sale` en `app.py`, sección
"Simulación de cobro ATH Móvil") se reemplazaría por una llamada real a su
API para generar el cobro (pATH) y confirmar el pago vía webhook, lo cual
requiere un acuerdo de comerciante con ATH Business.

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
- **Recibo**: llena `BUSINESS_NAME`, `BUSINESS_ADDRESS` y `MERCHANT_ID`
  (número de Registro de Comerciante) para que salgan en el recibo.
- **Registros**: nunca se borran ventas (solo se anulan con motivo). Guarda
  los backups y los CSV fuera del servidor por los años que te indique tu CPA.

## Cómo correrlo

### Opción A — directo con Python (para probar rápido)

```bash
cd pos
pip install -r requirements.txt
python app.py
```

Abre `http://localhost:5055` en el navegador. Por seguridad, en este modo
solo escucha en tu máquina y sin debugger; usa `HOST=0.0.0.0` para abrirlo
en la red local y `FLASK_DEBUG=1` para el modo debug. Ya trae 4 productos de
ejemplo cargados para que puedas probar el flujo de inmediato.

### Opción B — Docker (recomendado para tu servidor)

```bash
cd pos
cp .env.example .env   # y edita usuarios, claves y datos del negocio
docker compose up -d --build
```

Esto construye la imagen, corre la app con `gunicorn` (no el servidor de
desarrollo de Flask) y guarda `negocito.db` en un volumen de Docker
(`negocito_data`) para que los datos sobrevivan a un `docker compose down`
o a un rebuild. Abre `http://TU_SERVIDOR:5055`.

Comandos útiles:

```bash
docker compose logs -f        # ver logs en vivo
docker compose down           # detener (los datos persisten en el volumen)
docker compose up -d --build  # reconstruir tras cambios en el código
```

Si prefieres Docker sin compose:

```bash
docker build -t negocito-pos .
docker run -d -p 5055:5055 -v negocito_data:/app/data --env-file .env --name negocito-pos negocito-pos
```

**Si ya tenías el contenedor corriendo** con una versión anterior: la imagen
ahora corre con un usuario sin privilegios (uid 10001), así que una sola vez
hay que darle el volumen existente:

```bash
docker compose run --rm -u root negocito-pos chown -R 10001:10001 /app/data
```

### Usuarios y contraseña

En Docker la app **no arranca sin contraseña**. Define en `.env` uno o varios
usuarios:

```bash
POS_USERS=dueno:una-clave-larga,cajero1:otra-clave-larga
```

Tras 10 intentos fallidos en 15 minutos, esa IP queda bloqueada 15 minutos.
Con `python app.py` (solo en tu máquina) la contraseña es opcional.

### HTTPS

La contraseña viaja en cada petición, así que fuera de tu red local usa
HTTPS. Lo más fácil es [Caddy](https://caddyserver.com/) en el mismo
servidor, con `POS_BIND=127.0.0.1` y `TRUST_PROXY=1` en `.env`, y este
`Caddyfile`:

```
caja.tudominio.com {
    reverse_proxy 127.0.0.1:5055
}
```

### Backups

El servicio `backup` guarda una copia diaria en `/app/data/backups` (las
últimas 30). Para una copia ahora o para sacarla del servidor:

```bash
docker compose exec negocito-pos python backup.py
docker compose cp negocito-pos:/app/data/backups ./backups
```

También puedes bajar una copia desde Reportes → "Descargar backup".

### Variables de entorno

| Variable | Default | Para qué |
| --- | --- | --- |
| `DB_DIR` | carpeta del código | Dónde vive `negocito.db` |
| `APP_TZ` | `America/Puerto_Rico` | Zona horaria de los reportes |
| `POS_USERS` | vacía | Usuarios: `ana:clave,luis:clave2` |
| `POS_USER` / `POS_PASSWORD` | vacías | Un solo usuario (alternativa) |
| `REQUIRE_AUTH` | `1` en Docker | No arrancar sin contraseña |
| `TRUST_PROXY` | `0` | `1` detrás de Caddy/Nginx |
| `POS_BIND` | `0.0.0.0` | Interfaz donde Docker publica el puerto |
| `BUSINESS_NAME`, `BUSINESS_ADDRESS`, `MERCHANT_ID` | — | Datos del recibo |
| `BACKUP_KEEP`, `BACKUP_INTERVAL_HOURS` | `30`, `24` | Backups automáticos |
| `HOST`, `PORT`, `FLASK_DEBUG` | `127.0.0.1`, `5055`, apagado | Solo para `python app.py` |

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

**Antes de exponerlo a internet real**: usa HTTPS (ver arriba) y claves
largas y distintas para cada usuario.

## Stack

- Backend: Flask + SQLite (archivo `negocito.db`; en Docker vive en el
  volumen `/app/data`, configurable con la variable `DB_DIR`)
- Servidor de producción: gunicorn (2 workers)
- Frontend: HTML/CSS/JS vanilla, sin build step, mobile-first
- Sin dependencias externas de pago (todo corre localmente)

## Siguientes pasos sugeridos

1. Integración real con la API de ATH Business (o Stripe/Square como
   respaldo para tarjeta).
2. Multi-negocio (hoy es de un solo negocio) y roles (dueño vs. cajero).
3. Certificación como terminal fiscal o integración con un procesador
   certificado por Hacienda.
4. Modo offline (service worker) para zonas con mala conexión o durante
   apagones — relevante dado el contexto energético de la isla.
