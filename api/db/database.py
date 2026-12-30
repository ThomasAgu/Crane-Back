''' This file is used to create a database connection and session for the FastAPI application. '''
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from api.config.constants import SQLITE_FILE


# Every deployment keeps its connection while Docker works: a limited pool would leave the rest without one
engine = create_engine(SQLITE_FILE, connect_args={"check_same_thread": False}, poolclass=NullPool)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def create_db_and_tables():
    ''' Create database and tables '''
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS container_stats"))

    Base.metadata.create_all(bind=engine)
    inspector = inspect(engine)
    app_columns = {column["name"] for column in inspect(engine).get_columns("apps")}
    if "environment" not in app_columns:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE apps ADD COLUMN environment TEXT"))

    custom_alert_columns = {
        column["name"] for column in inspector.get_columns("custom_alerts")
    }
    if "overrides_global_alert" not in custom_alert_columns:
        with engine.begin() as connection:
            connection.execute(text(
                "ALTER TABLE custom_alerts "
                "ADD COLUMN overrides_global_alert VARCHAR"
            ))

    added_action_columns = []
    for column in ("firing_action", "resolved_action"):
        if column not in custom_alert_columns:
            with engine.begin() as connection:
                connection.execute(text(
                    f"ALTER TABLE custom_alerts ADD COLUMN {column} "
                    "VARCHAR NOT NULL DEFAULT 'do_nothing'"
                ))
            added_action_columns.append(column)

    if added_action_columns and "app_policies" in inspector.get_table_names():
        with engine.begin() as connection:
            for column in added_action_columns:
                connection.execute(text(
                    f"UPDATE custom_alerts SET {column} = COALESCE(("
                    f"SELECT {column} FROM app_policies "
                    "WHERE app_policies.alert_id = custom_alerts.id "
                    "ORDER BY app_policies.id LIMIT 1"
                    "), 'do_nothing')"
                ))

    alert_history_columns = {
        column["name"] for column in inspector.get_columns("alert_history")
    }
    if "fingerprint" not in alert_history_columns:
        with engine.begin() as connection:
            connection.execute(text(
                "ALTER TABLE alert_history ADD COLUMN fingerprint VARCHAR"
            ))
            connection.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_alert_history_fingerprint "
                "ON alert_history (fingerprint)"
            ))

    app_log_inspector = inspect(engine)
    has_unique_app_id = any(
        set(constraint["column_names"]) == {"app_id"}
        for constraint in app_log_inspector.get_unique_constraints("app_log_messages")
    ) or any(
        index["unique"] and set(index["column_names"]) == {"app_id"}
        for index in app_log_inspector.get_indexes("app_log_messages")
    )
    with engine.begin() as connection:
        if has_unique_app_id:
            connection.execute(text("""
                CREATE TABLE app_log_messages_new (
                    id INTEGER NOT NULL PRIMARY KEY,
                    app_id INTEGER NOT NULL,
                    status VARCHAR NOT NULL,
                    message TEXT NOT NULL,
                    checked_at DATETIME NOT NULL,
                    FOREIGN KEY(app_id) REFERENCES apps (id)
                )
            """))
            connection.execute(text("""
                INSERT INTO app_log_messages_new (id, app_id, status, message, checked_at)
                SELECT id, app_id, status, message, checked_at
                FROM (
                    SELECT id, app_id, status, message, checked_at,
                           ROW_NUMBER() OVER (
                               PARTITION BY app_id,
                                   CASE WHEN status = 'rejected'
                                        THEN 'rejected' ELSE 'non_rejected' END
                               ORDER BY checked_at DESC, id DESC
                           ) AS row_number
                    FROM app_log_messages
                )
                WHERE row_number = 1
            """))
            connection.execute(text("DROP TABLE app_log_messages"))
            connection.execute(text(
                "ALTER TABLE app_log_messages_new RENAME TO app_log_messages"
            ))
            connection.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_app_log_messages_id "
                "ON app_log_messages (id)"
            ))
        else:
            connection.execute(text("""
                DELETE FROM app_log_messages
                WHERE id IN (
                    SELECT id
                    FROM (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY app_id,
                                       CASE WHEN status = 'rejected'
                                            THEN 'rejected' ELSE 'non_rejected' END
                                   ORDER BY checked_at DESC, id DESC
                               ) AS row_number
                        FROM app_log_messages
                    )
                    WHERE row_number > 1
                )
            """))

        connection.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_app_log_messages_rejected_app_id
            ON app_log_messages (app_id)
            WHERE status = 'rejected'
        """))
        connection.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_app_log_messages_non_rejected_app_id
            ON app_log_messages (app_id)
            WHERE status != 'rejected'
        """))


def get_db():
    ''' Get database session '''
    with SessionLocal() as db:
        try:
            yield db
        finally:
            db.close()
