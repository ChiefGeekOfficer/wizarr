"""New Seerr native opt-in must not activate existing connections on upgrade."""

from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, text

from tests.test_migrations import migration_app, temp_db  # noqa: F401


def test_upgrade_preserves_plex_flags_and_keeps_native_import_off(
    migration_app,  # noqa: F811
    temp_db,  # noqa: F811
):
    with migration_app.app_context():
        upgrade(revision="20261213_native_migration")
        engine = create_engine(temp_db)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO media_server (id,name,server_type,url,api_key,verified,created_at,allow_downloads,allow_live_tv,allow_mobile_uploads,hide_users_from_login) VALUES (101,'Example Plex','plex','http://plex.example.test','test',1,'2026-12-01',0,0,0,1),(102,'Example Jellyfin','jellyfin','http://jellyfin.example.test','test',1,'2026-12-01',0,0,0,1)"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO ombi_connection (id,name,connection_type,media_server_id,provision_plex_users,enable_watchlist_sync,created_at,updated_at) VALUES (101,'Plex requests','overseerr',101,1,1,'2026-12-01','2026-12-01'),(102,'Native requests','overseerr',102,1,0,'2026-12-01','2026-12-01')"
                )
            )
        upgrade(revision="20261214_seerr_media_users")
        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT id,provision_plex_users,enable_watchlist_sync,provision_media_users FROM ombi_connection ORDER BY id"
                )
            ).all() == [(101, 1, 1, 0), (102, 1, 0, 0)]
        downgrade(revision="20261213_native_migration")
        with engine.connect() as connection:
            assert connection.execute(
                text(
                    "SELECT id,provision_plex_users,enable_watchlist_sync FROM ombi_connection ORDER BY id"
                )
            ).all() == [(101, 1, 1), (102, 1, 0)]
        engine.dispose()
