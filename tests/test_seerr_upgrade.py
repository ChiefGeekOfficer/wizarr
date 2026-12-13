"""Upgrade existing portal users without enrolling them or changing approvals."""

from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, inspect, text

from tests.test_migrations import migration_app, temp_db  # noqa: F401


def test_existing_grant_stays_unshared(migration_app, temp_db):  # noqa: F811
    previous = "20261221_member_hub"
    with migration_app.app_context():
        upgrade(revision=previous)
        engine = create_engine(temp_db)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO user (id,token,username,code,is_disabled,is_ldap_user) VALUES (71,'token','member','code',0,0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO portal_grant (user_id,binding,nonce,contact_email) VALUES (71,'bound','old','member@example.org')"
                )
            )
        upgrade(revision="20261223_seerr")
        with engine.connect() as conn:
            assert (
                conn.execute(text("SELECT count(*) FROM seerr_link")).scalar_one() == 0
            )
            assert conn.execute(
                text(
                    "SELECT binding,nonce,contact_email,shared_binding FROM portal_grant WHERE user_id=71"
                )
            ).one() == ("bound", "old", "member@example.org", None)
        downgrade(revision=previous)
        assert not inspect(engine).has_table("seerr_link")
        with engine.connect() as conn:
            assert conn.execute(
                text(
                    "SELECT binding,nonce,contact_email FROM portal_grant WHERE user_id=71"
                )
            ).one() == ("bound", "old", "member@example.org")
        engine.dispose()
