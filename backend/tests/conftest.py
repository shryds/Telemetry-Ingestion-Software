# S = 7402
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.config import settings  # noqa: E402

# Point the app at a separate database before app.db creates its engine, so tests never touch
# development data. The test database is created and migrated on first use.
_dev_url = make_url(settings.database_url)
TEST_URL = _dev_url.set(database=f"{_dev_url.database}_test")
settings.database_url = TEST_URL.render_as_string(hide_password=False)


def _ensure_test_database():
    admin = create_engine(_dev_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        if not conn.scalar(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": TEST_URL.database}):
            conn.execute(text(f'CREATE DATABASE "{TEST_URL.database}"'))
    admin.dispose()

    from alembic import command
    from alembic.config import Config
    command.upgrade(Config(str(BACKEND / "alembic.ini")), "head")


_ensure_test_database()


@pytest.fixture
def db():
    """Empty tables before the test; yields the app's engine."""
    from app.db import engine
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE telemetry, event_registry, carts, ingest_conflicts, deliveries RESTART IDENTITY"))
    yield engine
