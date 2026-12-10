#!/bin/sh
# Lo corre PostgreSQL una sola vez, al crear el volumen de datos.
# La app usa el rol kaja_app, que NO es superusuario: así PostgreSQL le aplica
# el aislamiento entre negocios (Row-Level Security). Un superusuario lo saltaría.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v app_password="$KAJA_DB_PASSWORD" <<'SQL'
CREATE ROLE kaja_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'app_password';
ALTER DATABASE kaja OWNER TO kaja_app;
ALTER SCHEMA public OWNER TO kaja_app;
SQL
