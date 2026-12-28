import os
from logging.config import fileConfig

# INSTALL.md has the user write DATABASE_URL into .env and THEN run
# `alembic upgrade head`. Alembic is its own entrypoint and never boots
# app.config, so without this the .env is ignored, sqlalchemy.url falls back
# to the placeholder in alembic.ini, and the user gets
# `FATAL: password authentication failed for user "user"` — a user they
# never created, with no hint that the .env they just edited was unread.
# override=False so a real exported DATABASE_URL (Docker) still wins.
# The desktop launcher (and a restore, the test suite, the QA harness) names
# the .env the app reads in SLOWBOOKS_ENV_FILE: read that one, as
# app/config.py does, so a migration sees the secrets the server sees. The
# checkout's own .env named a different PAYROLL_ENCRYPTION_SECRET, and a
# migration that encrypts (e2b7c4d9a1f3) used a key the app never does.
try:
    from dotenv import load_dotenv

    if os.getenv("SLOWBOOKS_ENV_FILE"):
        load_dotenv(os.environ["SLOWBOOKS_ENV_FILE"], override=False)
    else:
        load_dotenv(override=False)
except ImportError:  # pragma: no cover - dotenv is in requirements.txt
    pass

from sqlalchemy import engine_from_config
from sqlalchemy import pool

from alembic import context

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Programmatic callers (company_service creating a NEW company database)
# pass an explicit URL via config.attributes — that wins, so a per-company
# migration never gets clobbered by the process-wide DATABASE_URL.
# Otherwise, override sqlalchemy.url from DATABASE_URL env var (Docker).
_url_override = config.attributes.get("database_url") or os.getenv("DATABASE_URL")
if _url_override:
    # Alembic passes ini options through ConfigParser interpolation. Preserve
    # literal percent signs in company paths and URL-encoded connection fields.
    config.set_main_option("sqlalchemy.url", _url_override.replace("%", "%%"))

# Interpret the config file for Python logging.
# disable_existing_loggers=False: alembic also runs in-process (desktop
# company creation, the frozen launcher) — the default True silently
# kills every already-created app logger, eating the very tracebacks
# that explain a failed migration.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

from app.database import Base  # noqa: E402 - load the environment first
from app.models import *  # noqa: E402,F401,F403 — import all models for autogenerate

target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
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

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
