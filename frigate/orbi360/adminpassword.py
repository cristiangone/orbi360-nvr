"""New password for the admin user, without restarting the NVR.

Frigate's way is auth.reset_admin_password in config.yml: it prints a new
password on startup, but only while the option stays there, so it resets the
password again on every restart. On the lab NVR that option was left behind
twice (2026-11) and the password kept changing after restarts and updates.

This writes the hash straight into the users table (the login reads it on each
attempt) and removes a leftover reset_admin_password from config.yml:

    orbi360-clave-admin            new random password, printed once
    orbi360-clave-admin --limpiar  only remove a leftover reset_admin_password
"""

import re
import secrets
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import yaml

from frigate.const import DEFAULT_DB_PATH
from frigate.orbi360 import camlocator

DEFAULT_ITERATIONS = 600000
RESET_LINE = re.compile(r"^\s+reset_admin_password:\s*(true|True|yes)\s*(#.*)?$")


def remove_reset_option(text: str) -> tuple[str, bool]:
    """config.yml text without reset_admin_password (and without an auth: left empty)."""
    lines = text.split("\n")
    kept = [line for line in lines if not RESET_LINE.match(line)]
    if len(kept) == len(lines):
        return text, False
    out = []
    for i, line in enumerate(kept):
        if line.rstrip() == "auth:":
            following = next((n for n in kept[i + 1 :] if n.strip()), "")
            if not following.startswith((" ", "\t")):
                continue
        out.append(line)
    return "\n".join(out), True


def _config() -> dict:
    try:
        return yaml.safe_load(camlocator.CONFIG_FILE.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {}


def clean_config() -> bool:
    path = camlocator.CONFIG_FILE
    try:
        text = path.read_text()
    except OSError:
        return False
    new, changed = remove_reset_option(text)
    if changed:
        tmp = path.with_suffix(".yml.tmp")
        tmp.write_text(new)
        tmp.replace(path)
    return changed


def set_admin_password(password: str, db_path: str, iterations: int, hasher) -> None:
    db = sqlite3.connect(db_path, timeout=30)
    try:
        now = str(datetime.now())
        pw_hash = hasher(password, iterations=iterations)
        cur = db.execute(
            "UPDATE user SET password_hash = ?, password_changed_at = ? WHERE username = 'admin'",
            (pw_hash, now),
        )
        if cur.rowcount == 0:
            db.execute(
                "INSERT INTO user (username, role, password_hash, password_changed_at, notification_tokens)"
                " VALUES ('admin', 'admin', ?, ?, '[]')",
                (pw_hash, now),
            )
        db.commit()
    finally:
        db.close()


def main(argv: list[str]) -> int:
    if clean_config():
        print(
            "Quitado auth.reset_admin_password de config.yml: cambiaba la clave en cada reinicio."
        )
    if "--limpiar" in argv[1:]:
        return 0
    from frigate.api.auth import hash_password

    cfg = _config()
    db_path = (cfg.get("database") or {}).get("path") or DEFAULT_DB_PATH
    iterations = (cfg.get("auth") or {}).get("hash_iterations") or DEFAULT_ITERATIONS
    if not Path(db_path).exists():
        print(f"No existe la base de datos {db_path}", file=sys.stderr)
        return 1
    password = secrets.token_urlsafe(12)
    set_admin_password(password, db_path, int(iterations), hash_password)
    print("Clave nueva de admin (no se vuelve a mostrar):")
    print(f"    {password}")
    print("Entra con ella y cámbiala en Ajustes > Usuarios. No hace falta reiniciar.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
