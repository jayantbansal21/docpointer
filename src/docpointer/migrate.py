"""Apply the files in migrations/ in name order. Run it with: python -m docpointer.migrate"""

from pathlib import Path

import psycopg

from docpointer.config import get_settings

MIGRATIONS_DIR = Path("migrations")
LOCK_ID = 7_310_001


def migrate(database_url: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Return the names of the files that this call applied."""
    files = sorted(directory.glob("*.sql"))
    if not files:
        raise FileNotFoundError(f"No migrations in {directory.resolve()}")
    applied = []
    # One transaction: all the new files apply, or none. The lock makes a second caller wait.
    with psycopg.connect(database_url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        known = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
        for file in files:
            if file.name not in known:
                conn.execute(file.read_bytes())
                conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (file.name,))
                applied.append(file.name)
    return applied


if __name__ == "__main__":
    print("Applied:", migrate(get_settings().database_url) or "nothing new")
