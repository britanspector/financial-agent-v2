import argparse
import sqlite3
from pathlib import Path

from sqlalchemy import create_engine, delete, insert, select
from sqlalchemy.orm import Session

from app.core.config import ROOT_DIR, settings
from app.core.security import hash_password
from app.db.models import AppUser, Base, FIN_MODELS, FIN_TABLES


def seed_users(session: Session) -> None:
    users = [("advisor1", "Advisor123!", "advisor", [f"syn-user-{i:04d}" for i in range(1, 21)]), ("compliance1", "Compliance123!", "compliance", []), ("admin1", "Admin123!", "admin", [])]
    for username, password, role, clients in users:
        row = session.scalar(select(AppUser).where(AppUser.username == username))
        if row:
            row.role, row.allowed_client_ids, row.password_hash = role, clients, hash_password(password)
        else:
            session.add(AppUser(username=username, password_hash=hash_password(password), role=role, allowed_client_ids=clients))


def import_sqlite(session: Session, source: Path, limit: int | None = None) -> None:
    conn = sqlite3.connect(source)
    conn.row_factory = sqlite3.Row
    try:
        for name, columns in FIN_TABLES.items():
            model = FIN_MODELS[name]
            session.execute(delete(model))
            rows = [dict(row) for row in conn.execute(f'SELECT {", ".join(columns)} FROM "{name}"' + (f" LIMIT {int(limit)}" if limit else ""))]
            for start in range(0, len(rows), 2000):
                session.execute(insert(model), rows[start:start + 2000])
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    default_source = ROOT_DIR.parent / "financial-agent" / "data" / "synthetic-2000.db"
    parser.add_argument("--from-sqlite", type=Path, default=default_source if default_source.exists() else None)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    engine = create_engine(settings.database_sync_url)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        seed_users(session)
        if args.from_sqlite:
            import_sqlite(session, args.from_sqlite, args.limit)
        session.commit()


if __name__ == "__main__":
    main()
