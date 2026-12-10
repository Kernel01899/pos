#!/bin/sh
# Copia de seguridad de TODOS los negocios con pg_dump, cada BACKUP_INTERVAL_HOURS.
# Corre como superusuario de PostgreSQL porque el rol de la app no puede leer
# los datos de todos los negocios a la vez (eso es justo lo que impide RLS).
# Restaurar: pg_restore --clean --if-exists -d kaja /backups/kaja-AAAAMMDD-HHMMSS.dump
set -u
KEEP="${BACKUP_KEEP:-30}"
INTERVAL="${BACKUP_INTERVAL_HOURS:-24}"
mkdir -p /backups
until pg_isready -q; do sleep 2; done
while true; do
  file="/backups/kaja-$(date +%Y%m%d-%H%M%S).dump"
  if pg_dump --format=custom --file="$file.tmp" kaja && mv "$file.tmp" "$file"; then
    echo "Backup guardado: $file"
  else
    echo "Backup falló" >&2
    rm -f "$file.tmp"
  fi
  # Deja solo las últimas $KEEP copias.
  ls -1t /backups/kaja-*.dump 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f
  sleep "$(awk "BEGIN { print int($INTERVAL * 3600) }")"
done
