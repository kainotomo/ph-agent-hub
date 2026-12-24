# =============================================================================
# PH Agent Hub — Alembic Environment Configuration
# =============================================================================

import os
import sys
from logging.config import fileConfig

# Ensure /app is on sys.path so `src.*` imports resolve inside the container
# env.py is at /app/src/db/migrations/env.py, so 4x dirname = /app
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))

from alembic import context
from sqlalchemy import create_engine

# Alembic Config object
config = context.config

# Set up Python logging from alembic.ini.
# Issue #794 — ``fileConfig`` defaults to ``disable_existing_loggers=True``,
# which sets every logger not named in alembic.ini (i.e. all of ``src.*``) to
# disabled for the rest of the process.  The test suite runs the migration
# tests before its caplog assertions, so those assertions captured nothing.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Import all ORM models so Alembic can autogenerate migrations
from src.db.base import Base
from src.db.orm import *  # noqa: F401, F403 — ensure all table metadata is loaded

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    Configures the context with just a URL and not an Engine.
    Calls to context.execute() emit the SQL to the script output.
    """
    url = os.environ["DATABASE_URL"]
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    Creates an Engine from the DATABASE_URL environment variable
    and associates a connection with the context.

    Note: We use pymysql (sync) here instead of aiomysql because Alembic
    runs synchronously. The DATABASE_URL is rewritten to use pymysql.
    """
    url = os.environ["DATABASE_URL"]
    # Alembic runs synchronously, so replace async driver with sync driver
    url = url.replace("aiomysql", "pymysql")
    connectable = create_engine(url)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
