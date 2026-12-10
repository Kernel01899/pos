"""
Lee VERSION y CHANGELOG.md.

    python scripts/versiones.py check BASE_SHA   # en un PR: la versión subió y tiene su sección
    python scripts/versiones.py releases         # imprime JSON: [{version, commit, notas}]

"commit" es el de la línea "Commit:" de la sección, o null para la versión
actual (se usa el commit del merge).
"""
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HEADER = re.compile(r"^## (\d+\.\d+\.\d+)\b.*$", re.M)
COMMIT = re.compile(r"^Commit: ([0-9a-f]{7,40})", re.M)


def parse(text):
    parts = HEADER.split(text)
    out = []
    for i in range(1, len(parts), 2):
        version, body = parts[i], parts[i + 1].strip()
        m = COMMIT.search(body)
        out.append({"version": version, "commit": m.group(1) if m else None, "notas": body})
    return out


def as_tuple(v):
    return tuple(int(x) for x in v.split("."))


def current_version():
    return (ROOT / "VERSION").read_text().strip()


def check(base):
    version = current_version()
    try:
        old = subprocess.run(["git", "show", f"{base}:VERSION"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    except subprocess.CalledProcessError:
        old = "0.0.0"
    errors = []
    if as_tuple(version) <= as_tuple(old):
        errors.append(f"Sube la versión en VERSION (está en {version}, main tiene {old}).")
    sections = parse((ROOT / "CHANGELOG.md").read_text())
    if not sections or sections[0]["version"] != version:
        errors.append(f"La primera sección de CHANGELOG.md debe ser '## {version} — fecha' con lo que cambia.")
    elif not sections[0]["notas"]:
        errors.append(f"La sección {version} de CHANGELOG.md está vacía.")
    for e in errors:
        print(f"::error::{e}")
    if not errors:
        print(f"Versión {old} → {version}")
    return 1 if errors else 0


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "check" and len(sys.argv) == 3:
        sys.exit(check(sys.argv[2]))
    if cmd == "releases":
        print(json.dumps(parse((ROOT / "CHANGELOG.md").read_text()), ensure_ascii=False))
        return
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
