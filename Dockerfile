FROM python:3.11-slim

WORKDIR /app

# Dependencias primero para aprovechar la cache de capas de Docker
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# La base de datos SQLite vive en /app/data para poder montarla como volumen
# y que los datos sobrevivan a un `docker compose down` / rebuild.
# La app corre con un usuario sin privilegios, dueño solo de /app/data.
ENV DB_DIR=/app/data \
    REQUIRE_AUTH=1
RUN useradd --system --uid 10001 --no-create-home negocito \
    && mkdir -p /app/data \
    && chown negocito:negocito /app/data
USER negocito

EXPOSE 5055

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5055/healthz', timeout=4)" || exit 1

CMD ["gunicorn", "--bind", "0.0.0.0:5055", "--workers", "2", "--timeout", "60", "app:app"]
