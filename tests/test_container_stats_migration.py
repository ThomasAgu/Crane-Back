import os
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text

from api.db.database import create_db_and_tables
from api.db.models import Base


class ContainerStatsMigrationTests(unittest.TestCase):
    def test_startup_drops_legacy_container_stats_table(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = os.path.join(directory, "migration.db")
            test_engine = create_engine(f"sqlite:///{database_path}")
            try:
                Base.metadata.create_all(bind=test_engine)
                with test_engine.begin() as connection:
                    connection.execute(text(
                        "CREATE TABLE container_stats ("
                        "id INTEGER PRIMARY KEY, "
                        "app_id INTEGER NOT NULL, "
                        "cpu_percentage TEXT NOT NULL)"
                    ))
                    connection.execute(text(
                        "INSERT INTO container_stats (app_id, cpu_percentage) "
                        "VALUES (1, '10')"
                    ))

                with patch("api.db.database.engine", test_engine):
                    create_db_and_tables()

                self.assertFalse(inspect(test_engine).has_table("container_stats"))
            finally:
                test_engine.dispose()


if __name__ == "__main__":
    unittest.main()
