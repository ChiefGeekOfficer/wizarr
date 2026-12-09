"""A populated stable database gains only opt-in fields; downgrade retains invites."""

from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, inspect, text

from app import create_app
from app.config import BaseConfig


def test_existing_invitation_stays_opted_out_through_upgrade_and_rollback(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'watchstate-upgrade.db'}"

    class Config(BaseConfig):
        TESTING = True
        SQLALCHEMY_DATABASE_URI = database_url

    app = create_app(Config)
    engine = create_engine(database_url)
    with app.app_context():
        upgrade(revision="20261208_existing_connect")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO invitation (id, code, used, created) VALUES (1, 'EXISTING', 0, '2026-12-01')"
                )
            )
        upgrade(revision="20261209_watchstate")
        with engine.connect() as conn:
            assert conn.execute(
                text(
                    "SELECT code, watchstate_mode, watchstate_source_email FROM invitation WHERE id=1"
                )
            ).one() == ("EXISTING", None, None)
            assert (
                conn.execute(text("SELECT count(*) FROM watchstate_link")).scalar() == 0
            )
        fks = inspect(engine).get_foreign_keys("watchstate_link")
        assert len(fks) == 2
        assert all(fk["options"]["ondelete"] == "SET NULL" for fk in fks)
        downgrade(revision="20261208_existing_connect")
        with engine.connect() as conn:
            assert (
                conn.execute(text("SELECT code FROM invitation WHERE id=1")).scalar()
                == "EXISTING"
            )
        assert "watchstate_link" not in inspect(engine).get_table_names()
    engine.dispose()
