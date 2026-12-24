from alembic import context
from sqlalchemy import create_engine

from appdaemon.storage import metadata
import appdaemon.auth as _auth_models  # noqa: F401 - register declarative models


config = context.config
target_metadata = metadata


def run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    connection = config.attributes.get("connection")
    if connection is None:
        url = config.get_main_option("sqlalchemy.url")
        sync_url = url.replace("sqlite+aiosqlite", "sqlite+pysqlite")
        engine = create_engine(sync_url)
        with engine.connect() as connection:
            run_migrations(connection)
            engine.dispose()
    else:
        run_migrations(connection)
