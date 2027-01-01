import asyncio
from logging.config import fileConfig

from alembic import context

from backend.app.database.connection import (
    Base,
    engine,
    database_url,
    close_database,
)

import backend.app.models


config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline():
    context.configure(
        url=database_url.render_as_string(
            hide_password=False
        ),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        render_as_batch=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection):
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        render_as_batch=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_sqlite_batch_migrations(connection):
    """Run SQLite table rebuilds in an explicit transaction."""

    if connection.dialect.name != "sqlite":
        raise RuntimeError(
            "SQLite batch mode requires SQLite"
        )

    if connection.in_transaction():
        raise RuntimeError(
            "Migration requires a fresh connection"
        )

    try:
        connection.exec_driver_sql(
            "PRAGMA foreign_keys=OFF"
        )

        enabled = connection.exec_driver_sql(
            "PRAGMA foreign_keys"
        ).scalar_one()

        if enabled != 0:
            raise RuntimeError(
                "Could not disable migration foreign keys"
            )

        connection.commit()

        connection.exec_driver_sql("BEGIN IMMEDIATE")

        existing_violations = connection.exec_driver_sql(
            "PRAGMA foreign_key_check"
        ).fetchall()

        if existing_violations:
            raise RuntimeError(
                "Database has existing foreign key violations"
            )

        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            render_as_batch=True,
            transactional_ddl=True,
        )

        with context.begin_transaction():
            context.run_migrations()

        violations = connection.exec_driver_sql(
            "PRAGMA foreign_key_check"
        ).fetchall()

        if violations:
            raise RuntimeError(
                f"Migration foreign key violations: {violations}"
            )

        integrity = connection.exec_driver_sql(
            "PRAGMA integrity_check"
        ).scalars().all()

        if integrity != ["ok"]:
            raise RuntimeError(
                f"Migration integrity failure: {integrity}"
            )

        connection.commit()

        print("Migration integrity: PASSED")
        print("Migration foreign keys: PASSED")

    except BaseException:
        connection.rollback()
        raise

    finally:
        if connection.in_transaction():
            connection.rollback()

        connection.exec_driver_sql(
            "PRAGMA foreign_keys=ON"
        )

        enabled = connection.exec_driver_sql(
            "PRAGMA foreign_keys"
        ).scalar_one()

        connection.commit()

        if enabled != 1:
            connection.invalidate()
            raise RuntimeError(
                "Failed to restore foreign key enforcement"
            )

        print("Foreign key enforcement restored: PASSED")


async def run_async_migrations():
    try:
        async with engine.connect() as connection:
            options = context.get_x_argument(
                as_dictionary=True
            )

            if options.get("sqlite_batch") == "true":
                await connection.run_sync(
                    run_sqlite_batch_migrations
                )
            else:
                await connection.run_sync(
                    do_run_migrations
                )
    finally:
        await close_database()


def run_migrations_online():
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
