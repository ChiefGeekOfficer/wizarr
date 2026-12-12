"""Upgrading must never grant portal access to an existing media account."""

from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, inspect, text

from tests.test_migrations import migration_app, temp_db  # noqa: F401


def test_portal_migration_round_trip(migration_app, temp_db):  # noqa: F811
    tables = {"portal_token", "portal_grant", "portal_request", "portal_reminder"}
    with migration_app.app_context():
        upgrade(revision="20261214_seerr_media_users")
        engine = create_engine(temp_db)
        with engine.begin() as connection:
            connection.execute(
                text(
                    """INSERT INTO user (id,username,token,code,email,is_disabled,is_ldap_user)
                VALUES (963,'member','existing','legacy','member@example.com',0,0)"""
                )
            )
        upgrade(revision="20261216_portal_reminders")
        assert tables <= set(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT count(*) FROM portal_grant")
                ).scalar_one()
                == 0
            )
        downgrade(revision="20261214_seerr_media_users")
        assert tables.isdisjoint(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT username FROM user WHERE id=963")
                ).scalar_one()
                == "member"
            )
        engine.dispose()
