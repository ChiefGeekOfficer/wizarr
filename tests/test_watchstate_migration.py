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


def test_discovery_cache_upgrade_and_rollback_preserve_saved_matches(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'watchstate-discovery-upgrade.db'}"

    class Config(BaseConfig):
        TESTING = True
        SQLALCHEMY_DATABASE_URI = database_url

    app = create_app(Config)
    engine = create_engine(database_url)
    with app.app_context():
        upgrade(revision="20261209_watchstate")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO invitation (id,code,used,created,watchstate_mode) VALUES (1,'PRESERVED',0,'2026-12-01','two_way')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO watchstate_link (id,automatic,state,action,mode,identity,message,created_at,updated_at) VALUES (1,0,'review','copy','map','family','Preserve sync outcome','2026-12-01','2026-12-01')"
                )
            )
        upgrade(revision="20261210_ws_discovery")
        with engine.connect() as conn:
            assert (
                conn.execute(text("SELECT count(*) FROM watchstate_discovery")).scalar()
                == 0
            )
            assert conn.execute(
                text("SELECT identity,state,message FROM watchstate_link")
            ).one() == ("family", "review", "Preserve sync outcome")
        downgrade(revision="20261209_watchstate")
        assert "watchstate_discovery" not in inspect(engine).get_table_names()
        with engine.connect() as conn:
            assert conn.execute(
                text("SELECT code,watchstate_mode FROM invitation")
            ).one() == ("PRESERVED", "two_way")
            assert conn.execute(
                text("SELECT identity,state,message FROM watchstate_link")
            ).one() == ("family", "review", "Preserve sync outcome")
    engine.dispose()


def test_phase_results_upgrade_and_rollback_preserve_previous_sync(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'watchstate-results-upgrade.db'}"

    class Config(BaseConfig):
        TESTING = True
        SQLALCHEMY_DATABASE_URI = database_url

    app = create_app(Config)
    engine = create_engine(database_url)
    with app.app_context():
        upgrade(revision="20261210_ws_discovery")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO watchstate_link (id,automatic,state,action,mode,identity,message,created_at,updated_at) VALUES (1,0,'review','copy','map','family','Existing outcome','2026-12-01','2026-12-01')"
                )
            )
        upgrade(revision="20261211_ws_results")
        with engine.begin() as conn:
            assert conn.execute(
                text(
                    "SELECT identity,state,message,result_details FROM watchstate_link"
                )
            ).one() == ("family", "review", "Existing outcome", None)
            conn.execute(
                text("UPDATE watchstate_link SET result_details=:details WHERE id=1"),
                {"details": '{"import":{"status":"completed"}}'},
            )
        downgrade(revision="20261210_ws_discovery")
        assert "result_details" not in {
            column["name"] for column in inspect(engine).get_columns("watchstate_link")
        }
        with engine.connect() as conn:
            assert conn.execute(
                text("SELECT identity,state,message FROM watchstate_link")
            ).one() == ("family", "review", "Existing outcome")
    engine.dispose()
