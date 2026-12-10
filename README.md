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
  en la hora de Puerto Rico (configurable con `APP_TZ`).

## Nota sobre "ATH Móvil"

El botón de pago con ATH Móvil genera una **referencia simulada**
(`ATH-SIM-XXXXXXXX`). No hay integración real con la API de ATH Business —
eso requeriría credenciales de comerciante reales. En una versión de
producción, ese punto del código (`create_sale` en `app.py`, sección
"Simulación de cobro ATH Móvil") se reemplazaría por una llamada real a su
API para generar el cobro (pATH) y confirmar el pago vía webhook.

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
docker run -d -p 5055:5055 -v negocito_data:/app/data --name negocito-pos negocito-pos
```

**Si ya tenías el contenedor corriendo** con una versión anterior: la imagen
ahora corre con un usuario sin privilegios (uid 10001), así que una sola vez
hay que darle el volumen existente:

```bash
docker compose run --rm -u root negocito-pos chown -R 10001:10001 /app/data
```

### Contraseña

Si defines `POS_USER` y `POS_PASSWORD` (por ejemplo en un archivo `.env`
junto a `docker-compose.yml`), toda la app pide usuario y contraseña. Sin
ellas la app queda abierta y lo avisa en el log.

```bash
echo "POS_USER=caja" >> .env
echo "POS_PASSWORD=una-clave-larga" >> .env
docker compose up -d
```

### Variables de entorno

| Variable | Default | Para qué |
| --- | --- | --- |
| `DB_DIR` | carpeta del código | Dónde vive `negocito.db` |
| `APP_TZ` | `America/Puerto_Rico` | Zona horaria de los reportes |
| `POS_USER` / `POS_PASSWORD` | vacías | Activan la contraseña |
| `HOST`, `PORT`, `FLASK_DEBUG` | `127.0.0.1`, `5055`, apagado | Solo para `python app.py` |

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

**Antes de exponerlo a internet real**: pon esto detrás de un reverse proxy
con HTTPS (Nginx, Caddy o Traefik) y activa la contraseña
(`POS_USER`/`POS_PASSWORD`): sin ella, cualquiera que llegue a la URL puede
vender y editar inventario.

## Stack

- Backend: Flask + SQLite (archivo `negocito.db`; en Docker vive en el
  volumen `/app/data`, configurable con la variable `DB_DIR`)
- Servidor de producción: gunicorn (2 workers)
- Frontend: HTML/CSS/JS vanilla, sin build step, mobile-first
- Sin dependencias externas de pago (todo corre localmente)

## Siguientes pasos sugeridos

1. Integración real con la API de ATH Business (o Stripe/Square como
   respaldo para tarjeta).
2. Autenticación multi-negocio (hoy es de un solo negocio).
3. Exportar reportes a PDF/CSV para el CPA del negocio.
4. Modo offline (service worker) para zonas con mala conexión o durante
   apagones — relevante dado el contexto energético de la isla.
