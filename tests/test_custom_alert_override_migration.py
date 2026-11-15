import os
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text

from api.db.database import create_db_and_tables
from api.db.models import Base


class CustomAlertOverrideMigrationTests(unittest.TestCase):
    def test_startup_adds_global_override_column_to_existing_database(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = os.path.join(directory, "migration.db")
            test_engine = create_engine(f"sqlite:///{database_path}")
            try:
                Base.metadata.create_all(bind=test_engine)
                with test_engine.begin() as connection:
                    connection.execute(text(
                        "ALTER TABLE custom_alerts "
                        "DROP COLUMN overrides_global_alert"
                    ))

                with patch("api.db.database.engine", test_engine):
                    create_db_and_tables()

                columns = {
                    column["name"]
                    for column in inspect(test_engine).get_columns("custom_alerts")
                }
                self.assertIn("overrides_global_alert", columns)
            finally:
                test_engine.dispose()


if __name__ == "__main__":
    unittest.main()
