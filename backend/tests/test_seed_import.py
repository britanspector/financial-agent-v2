import sqlite3
import shutil
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.db.models import Base, FIN_MODELS
from app.db.seed import import_sqlite


def test_seed_sqlite_import_limit_is_idempotent():
    tmp_path = Path(__file__).parent / f".seed-fixture-{uuid4().hex}"
    tmp_path.mkdir()
    source = tmp_path / "fixture.db"
    sqlite3.connect(source).close()
    source_conn = sqlite3.connect(source)
    source_conn.executescript("CREATE TABLE users (user_id TEXT, name_alias TEXT, age_band TEXT, risk_level TEXT, region TEXT, customer_tier TEXT, created_at TEXT);")
    source_conn.execute("INSERT INTO users VALUES ('syn-user-0001','Demo','30-39','medium','CN','A','2026-01-01')")
    source_conn.commit(); source_conn.close()
    for name, columns in __import__("app.db.models", fromlist=["FIN_TABLES"]).FIN_TABLES.items():
        if name == "users":
            continue
        conn = sqlite3.connect(source)
        conn.execute(f'CREATE TABLE "{name}" ({", ".join(f"{column} TEXT" for column in columns)})')
        conn.commit(); conn.close()
    engine = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            import_sqlite(session, source, limit=5)
            session.commit()
            first = session.scalar(select(func.count()).select_from(FIN_MODELS["users"]))
            import_sqlite(session, source, limit=5)
            session.commit()
            second = session.scalar(select(func.count()).select_from(FIN_MODELS["users"]))
        assert first == second == 1
    finally:
        engine.dispose()
        shutil.rmtree(tmp_path)
