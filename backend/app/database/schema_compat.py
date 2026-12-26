"""Additive compatibility schema updates for existing AUTOMATE SDL databases."""
from sqlalchemy import inspect, text
from app.database.session import engine, Base
from app import models  # noqa: F401

COLUMNS = {
    "campaigns": {
        "execution_order": "TEXT", "current_experiment_id": "VARCHAR(140)",
        "source_campaign_id": "VARCHAR(100)", "run_number": "INTEGER NOT NULL DEFAULT 1",
        "failure_policy": "VARCHAR(30) NOT NULL DEFAULT 'pause'", "stop_reason": "TEXT",
    },
    "experiments": {
        "source_yaml": "TEXT", "source_path": "TEXT", "source_experiment_id": "VARCHAR(100)",
        "campaign_order": "INTEGER", "control_command": "VARCHAR(30) NOT NULL DEFAULT 'run'",
        "current_step_index": "INTEGER NOT NULL DEFAULT 0", "retry_step_index": "INTEGER",
        "scheduler_error": "TEXT",
    },
    "instruments": {"is_alive": "BOOLEAN", "last_heartbeat": "DATETIME", "heartbeat_message": "TEXT"},
    "users": {"password_hash": "VARCHAR(255)"},
    "tasks": {
        "task_id": "VARCHAR(120)", "step_id": "VARCHAR(120)", "instrument_id": "VARCHAR(100)", "operation": "VARCHAR(120)",
        "parameters": "JSON", "destination": "TEXT", "output_files": "JSON", "error": "TEXT",
        "started_at": "DATETIME", "completed_at": "DATETIME", "updated_at": "DATETIME",
    },
}

def ensure_schema():
    Base.metadata.create_all(bind=engine)
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table, columns in COLUMNS.items():
            existing = {c["name"] for c in inspector.get_columns(table)}
            for name, sql_type in columns.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"))
        # Backfill source identities for campaigns imported before reruns were supported.
        conn.execute(text("UPDATE campaigns SET source_campaign_id = campaign_id WHERE source_campaign_id IS NULL OR source_campaign_id = ''"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_campaigns_source_campaign_id ON campaigns (source_campaign_id)"))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_tasks_task_id ON tasks (task_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_instrument_id ON tasks (instrument_id)"))
        conn.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
        current = conn.execute(text("SELECT version_num FROM alembic_version")).fetchone()
        if current is None:
            conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('a19f4c2d8e71')"))
        else:
            conn.execute(text("UPDATE alembic_version SET version_num='a19f4c2d8e71'"))
