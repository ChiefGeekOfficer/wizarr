"""Playback migrations start empty and preserve existing people on rollback."""

from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, inspect, text

from tests.test_migrations import migration_app, temp_db  # noqa: F401


def test_playback_migration_round_trip(migration_app, temp_db):  # noqa: F811
    tables = {"playback_group", "playback_change"}
    with migration_app.app_context():
        upgrade(revision="20261216_portal_reminders")
        engine = create_engine(temp_db)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO identity (id,primary_username,created_at) VALUES (1001,'Member',CURRENT_TIMESTAMP)"
                )
            )
        upgrade(revision="20261217_playback_sync")
        assert tables <= set(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT count(*) FROM playback_group")
                ).scalar_one()
                == 0
            )
        downgrade(revision="20261216_portal_reminders")
        assert tables.isdisjoint(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT primary_username FROM identity WHERE id=1001")
                ).scalar_one()
                == "Member"
            )
        engine.dispose()
