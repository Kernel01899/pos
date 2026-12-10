"""
Copia de seguridad de la base de datos de Kaja (kaja.db).

Guarda una copia consistente (aunque la app esté vendiendo) en
DB_DIR/backups/ y borra las más viejas, dejando las últimas BACKUP_KEEP.

    python backup.py            # una copia ahora
    python backup.py --loop     # una copia cada BACKUP_INTERVAL_HOURS (para Docker)
"""
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

DB_DIR = Path(os.environ.get("DB_DIR", Path(__file__).parent))
DB_PATH = DB_DIR / "kaja.db"
LEGACY_DB_PATH = DB_DIR / "negocito.db"  # nombre de antes de llamarse Kaja
BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", DB_DIR / "backups"))
KEEP = int(os.environ.get("BACKUP_KEEP", 30))
INTERVAL_HOURS = float(os.environ.get("BACKUP_INTERVAL_HOURS", 24))


def backup_once() -> Path:
    db_path = DB_PATH if DB_PATH.exists() else LEGACY_DB_PATH
    if not db_path.exists():
        raise FileNotFoundError(f"No existe la base de datos {DB_PATH}")
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest_path = BACKUP_DIR / f"kaja-{datetime.now():%Y%m%d-%H%M%S}.db"
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    dest = sqlite3.connect(dest_path)
    with dest:
        src.backup(dest)
    src.close()
    dest.close()

    # Ordenadas por fecha de creación (incluye las viejas "negocito-*.db").
    backups = sorted(
        [*BACKUP_DIR.glob("kaja-*.db"), *BACKUP_DIR.glob("negocito-*.db")], key=lambda p: (p.stat().st_mtime_ns, p.name)
    )
    old = backups[:-KEEP] if KEEP > 0 else []
    for path in old:
        path.unlink()
    return dest_path


def main():
    if "--loop" in sys.argv:
        while True:
            try:
                print(f"Backup guardado: {backup_once()}", flush=True)
            except Exception as exc:  # seguir intentando en la próxima vuelta
                print(f"Backup falló: {exc}", file=sys.stderr, flush=True)
            time.sleep(INTERVAL_HOURS * 3600)
    else:
        print(f"Backup guardado: {backup_once()}")


if __name__ == "__main__":
    main()
