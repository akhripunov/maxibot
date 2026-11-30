#!/usr/bin/env python3
"""ME-71: migrate populated isolated PostgreSQL and verify exact catalog/data."""
import json
import os
import subprocess
import sys
from pathlib import Path
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.verify_migration_schema_contract import SCHEMA_SNAPSHOT_SQL
from scripts.migration_release_contract import validate_schema_snapshot

SOURCE = "0099_metrica_upload_reconciliation_v1"
TARGET = "0100_channel_connection_journal"


def main():
    url = os.environ["DATABASE_URL"]
    parsed = make_url(url)
    if parsed.drivername != "postgresql+psycopg2" or parsed.host not in {"127.0.0.1", "localhost"}:
        raise RuntimeError("isolated local PostgreSQL rehearsal only")
    engine = create_engine(url)
    schema = json.loads((ROOT / "docs/release/migration-risk-contract.json").read_text())["schema"]
    try:
        with engine.connect() as db:
            if inspect(db).has_table("alembic_version"):
                raise RuntimeError("rehearsal requires an empty database")
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", SOURCE], cwd=ROOT, check=True, timeout=600)
        with engine.begin() as db:
            validate_schema_snapshot(schema, json.loads(db.execute(text(SCHEMA_SNAPSHOT_SQL)).scalar_one()), "source")
            # Baseline ORM models remain usable; populate existing business data.
            from app.db.models import Admin, Channel
            from sqlalchemy.orm import Session
            with Session(bind=db) as session:
                admin = Admin(external_id="10001")
                session.add(admin)
                session.flush()
                session.add(Channel(admin_id=admin.id, external_id="-10001", title="Existing channel", public_slug="rehearsal-0100"))
                session.flush()
            before = {name: db.execute(text(f"SELECT row_to_json(t)::text FROM {name} t ORDER BY id")).scalars().all()
                      for name in ("admins", "channels", "channel_slug_registry")}
            assert len(before["admins"]) == len(before["channels"]) == 1
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", TARGET], cwd=ROOT, check=True, timeout=600)
        with engine.begin() as db:
            validate_schema_snapshot(schema, json.loads(db.execute(text(SCHEMA_SNAPSHOT_SQL)).scalar_one()), "target")
            after = {name: db.execute(text(f"SELECT row_to_json(t)::text FROM {name} t ORDER BY id")).scalars().all()
                     for name in before}
            assert before == after
            assert db.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == TARGET
            from app.db.models import ChannelConnectionJournalEvent
            from sqlalchemy.orm import Session
            with Session(bind=db) as session:
                session.add(ChannelConnectionJournalEvent(actor_id="10001", event="connect_clicked", status="started"))
                session.flush()
                assert session.query(ChannelConnectionJournalEvent).count() == 1
        print(f"POSTGRES_MIGRATION_REHEARSAL=PASS PATH={SOURCE}->{TARGET} EXISTING_DATA_UNCHANGED")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
