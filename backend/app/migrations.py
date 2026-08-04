from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Any


def migration_directory() -> Path:
    configured = os.getenv("MIGRATION_DIR")
    if configured:
        return Path(configured)
    container = Path("/app/migrations/postgres")
    return container if container.exists() else Path(__file__).resolve().parents[2] / "migrations" / "postgres"


def apply_postgres_migrations(connection: Any, *, check_only: bool = False) -> list[str]:
    directory = migration_directory()
    files = sorted(directory.glob("*.sql"))
    if not files:
        raise RuntimeError(f"MIGRATIONS_NOT_FOUND:{directory}")
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY, checksum TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        cursor.execute("SELECT version,checksum FROM schema_migrations")
        applied = dict(cursor.fetchall())
        for path in files:
            version = path.stem
            sql = path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(sql.encode()).hexdigest()
            if version in applied:
                if applied[version] != checksum:
                    raise RuntimeError(f"MIGRATION_CHECKSUM_MISMATCH:{version}")
                continue
            if check_only:
                raise RuntimeError(f"MIGRATION_PENDING:{version}")
            cursor.execute(sql)
            cursor.execute("INSERT INTO schema_migrations(version,checksum) VALUES(%s,%s)", (version, checksum))
    connection.commit()
    return [path.stem for path in files]


def main() -> None:
    import psycopg

    connection = psycopg.connect(os.environ["POSTGRES_DSN"], autocommit=False)
    try:
        versions = apply_postgres_migrations(connection, check_only=len(sys.argv) > 1 and sys.argv[1] == "check")
        print("migrations=" + ",".join(versions))
    finally:
        connection.close()


if __name__ == "__main__":
    main()
