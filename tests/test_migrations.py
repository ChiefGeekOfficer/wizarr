import pytest
from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from app import create_app
from app.config import BaseConfig
from app.models import WizardBundle, WizardBundleStep, WizardStep


class MigrationTestConfig(BaseConfig):
    TESTING = True
    WTF_CSRF_ENABLED = False
    # Use a temporary file database for migration testing
    SQLALCHEMY_DATABASE_URI = None  # Will be set dynamically


@pytest.fixture
def temp_db(tmp_path):
    """Return the URL of a new, empty SQLite database file."""
    return f"sqlite:///{tmp_path / 'migrations.db'}"


@pytest.fixture
def migration_app(temp_db):
    """Create app with temporary database for migration testing."""
    config = MigrationTestConfig()
    config.SQLALCHEMY_DATABASE_URI = temp_db

    app = create_app(config)  # type: ignore
    yield app


def test_migrated_schema_rejects_duplicate_bundle_position(session):
    """The conftest app runs all migrations. Two steps cannot share a bundle position."""
    bundle = WizardBundle(name="Bundle")
    first = WizardStep(server_type="plex", position=0, markdown="# First")
    second = WizardStep(server_type="plex", position=1, markdown="# Second")
    session.add_all([bundle, first, second])
    session.flush()
    session.add_all(
        [
            WizardBundleStep(bundle_id=bundle.id, step_id=first.id, position=0),
            WizardBundleStep(bundle_id=bundle.id, step_id=second.id, position=0),
        ]
    )

    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_emby_connect_upgrade_and_downgrade_preserve_existing_invites(
    migration_app, temp_db
):
    """Run on a pre-feature database, including live FK associations."""
    with migration_app.app_context():
        upgrade(revision="20261201_admin_session_token")
        engine = create_engine(temp_db)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO media_server (id, name, server_type, url, api_key, verified, created_at, allow_downloads, allow_live_tv, allow_mobile_uploads, hide_users_from_login) VALUES (51, 'Emby', 'emby', 'http://emby.invalid', 'test', 1, '2026-12-01', 0, 0, 0, 1)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO invitation (id, code, used, created) VALUES (51, 'OLD12345', 0, '2026-12-01')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO library (id, name, external_id, enabled, server_id) VALUES (51, 'Movies', 'movie-guid', 1, 51)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO invitation_server (invite_id, server_id, used) VALUES (51, 51, 0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO invite_library (invite_id, library_id) VALUES (51, 51)"
                )
            )
        upgrade(revision="20261207_emby_connect")
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT emby_account_mode FROM invitation WHERE id=51")
                ).scalar_one()
                is None
            )
            assert (
                conn.execute(
                    text("SELECT count(*) FROM emby_connect_onboarding")
                ).scalar_one()
                == 0
            )
        downgrade(revision="20261201_admin_session_token")
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT code FROM invitation WHERE id=51")
                ).scalar_one()
                == "OLD12345"
            )
            assert (
                conn.execute(
                    text("SELECT library_id FROM invite_library WHERE invite_id=51")
                ).scalar_one()
                == 51
            )
            assert (
                conn.execute(
                    text("SELECT server_id FROM invitation_server WHERE invite_id=51")
                ).scalar_one()
                == 51
            )
        upgrade(revision="20261207_emby_connect")
        engine.dispose()


def test_expired_user_event_migration_repairs_existing_data(migration_app, temp_db):
    """Test duplicate removal, disabled-state repair, and the unique index."""
    with migration_app.app_context():
        upgrade(revision="20260401_repair")

        engine = create_engine(temp_db)
        with engine.connect() as connection:
            expiry_time = "2026-08-01 00:00:00.000000"
            connection.execute(
                text("""
                    INSERT INTO "user"
                        (id, token, username, email, code, expires, is_disabled,
                         is_ldap_user)
                    VALUES
                        (42, 'token', 'expired-user', 'expired@example.com',
                         'EXPIRED', :expiry_time, 0, 0)
                """),
                {"expiry_time": expiry_time},
            )
            connection.execute(
                text("""
                    INSERT INTO expired_user
                        (original_user_id, username, expired_at, deleted_at)
                    VALUES
                        (42, 'expired-user', :expiry_time, :expiry_time),
                        (42, 'expired-user', :expiry_time, :expiry_time)
                """),
                {"expiry_time": expiry_time},
            )
            connection.commit()

        upgrade(revision="20260901_expired_unique")

        with engine.connect() as connection:
            event_count = connection.execute(
                text("SELECT COUNT(*) FROM expired_user")
            ).scalar_one()
            disabled = connection.execute(
                text('SELECT is_disabled FROM "user" WHERE id = 42')
            ).scalar_one()
            indexes = {
                row[1]
                for row in connection.execute(text("PRAGMA index_list(expired_user)"))
            }

            assert event_count == 1
            assert disabled == 1
            assert "uq_expired_user_event" in indexes

            with pytest.raises(IntegrityError):
                connection.execute(
                    text("""
                        INSERT INTO expired_user
                            (original_user_id, username, expired_at, deleted_at)
                        VALUES
                            (42, 'expired-user', :expiry_time, :expiry_time)
                    """),
                    {"expiry_time": expiry_time},
                )


def test_migration_downgrade(migration_app, temp_db):
    """The wizard bundle migration can be downgraded."""
    bundle_tables_sql = text(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('wizard_bundle', 'wizard_bundle_step')"
    )
    with migration_app.app_context():
        upgrade(revision="20250703_add_wizard_bundle_tables")

        engine = create_engine(temp_db)
        with engine.connect() as conn:
            tables = {row[0] for row in conn.execute(bundle_tables_sql)}
            assert tables == {"wizard_bundle", "wizard_bundle_step"}
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(invitation)"))
            }
            assert "wizard_bundle_id" in columns

        downgrade(revision="20250702_add_jellyfin_options")

        with engine.connect() as conn:
            remaining_tables = [row[0] for row in conn.execute(bundle_tables_sql)]
            assert not remaining_tables, (
                f"Tables not dropped during downgrade: {remaining_tables}"
            )

            result = conn.execute(text("PRAGMA table_info(invitation)"))
            columns = {row[1] for row in result}
            assert "wizard_bundle_id" not in columns, (
                "invitation.wizard_bundle_id column not removed"
            )


def test_wizard_step_category_migration_upgrade(migration_app, temp_db):
    """Test that the category field migration adds column with correct default."""
    with migration_app.app_context():
        # Run migrations up to just before the category migration
        upgrade(revision="fd5a34530162")

        # Verify wizard_step table exists but doesn't have category column yet
        engine = create_engine(temp_db)
        with engine.connect() as conn:
            result = conn.execute(text("PRAGMA table_info(wizard_step)"))
            columns_before = {row[1] for row in result}
            assert "category" not in columns_before, (
                "category column should not exist before migration"
            )

            # Insert a test wizard step without category
            conn.execute(
                text(
                    """
                    INSERT INTO wizard_step
                        (server_type, position, title, markdown, created_at, updated_at)
                    VALUES
                        ('plex', 0, 'Test Step', '# Test', datetime('now'), datetime('now'))
                    """
                )
            )
            conn.commit()

        # Now run the category migration
        upgrade(revision="20251005_add_category_to_wizard_step")

        # Verify the migration succeeded
        with engine.connect() as conn:
            # Check category column was added
            result = conn.execute(text("PRAGMA table_info(wizard_step)"))
            columns_after = {row[1]: row for row in result}
            assert "category" in columns_after, "category column not added"

            # Verify default value is 'post_invite'
            category_col = columns_after["category"]
            assert category_col[4] == "'post_invite'", (
                f"category default should be 'post_invite', got {category_col[4]}"
            )

            # Verify existing step got default category
            result = conn.execute(
                text("SELECT category FROM wizard_step WHERE server_type = 'plex'")
            )
            row = result.fetchone()
            assert row is not None, "Test step not found"
            assert row[0] == "post_invite", (
                f"Existing step should have category 'post_invite', got {row[0]}"
            )

            # Verify new unique constraint exists
            result = conn.execute(
                text(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='wizard_step'"
                )
            )
            row = result.fetchone()
            assert row is not None
            table_sql = row[0]
            assert "uq_step_server_category_pos" in table_sql, (
                "New unique constraint not found"
            )
            assert "server_type, category, position" in table_sql, (
                "Unique constraint should include category"
            )


def test_wizard_step_category_migration_downgrade(migration_app, temp_db):
    """Test that the category field migration can be downgraded without data loss."""
    with migration_app.app_context():
        # Run migrations up to and including the category migration
        upgrade(revision="20251005_add_category_to_wizard_step")

        # Insert test data with both pre_invite and post_invite steps
        engine = create_engine(temp_db)
        with engine.connect() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO wizard_step
                        (server_type, category, position, title, markdown, created_at, updated_at)
                    VALUES
                        ('plex', 'pre_invite', 0, 'Pre Step', '# Pre', datetime('now'), datetime('now')),
                        ('plex', 'post_invite', 0, 'Post Step', '# Post', datetime('now'), datetime('now'))
                    """
                )
            )
            conn.commit()

            # Verify both steps exist
            result = conn.execute(text("SELECT COUNT(*) FROM wizard_step"))
            row = result.fetchone()
            assert row is not None
            assert row[0] == 2, "Should have 2 test steps"

        # Now downgrade
        downgrade(revision="fd5a34530162")

        # Verify the downgrade succeeded
        with engine.connect() as conn:
            # Check category column was removed
            result = conn.execute(text("PRAGMA table_info(wizard_step)"))
            columns = {row[1] for row in result}
            assert "category" not in columns, "category column not removed"

            # Verify old unique constraint is restored
            result = conn.execute(
                text(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='wizard_step'"
                )
            )
            row = result.fetchone()
            assert row is not None
            table_sql = row[0]
            assert "uq_step_server_pos" in table_sql, (
                "Old unique constraint not restored"
            )
            assert "uq_step_server_category_pos" not in table_sql, (
                "New unique constraint should be removed"
            )

            # Verify post_invite step was preserved
            result = conn.execute(
                text("SELECT title FROM wizard_step WHERE server_type = 'plex'")
            )
            row = result.fetchone()
            assert row is not None, "Post-invite step should be preserved"
            assert row[0] == "Post Step", (
                f"Should preserve post_invite step, got {row[0]}"
            )

            # Verify only one step remains (pre_invite step should be dropped)
            result = conn.execute(text("SELECT COUNT(*) FROM wizard_step"))
            row = result.fetchone()
            assert row is not None
            count = row[0]
            assert count == 1, (
                f"Should have 1 step after downgrade (post_invite only), got {count}"
            )


def test_wizard_step_category_unique_constraint(migration_app, temp_db):
    """Test that the unique constraint works correctly with category field."""
    with migration_app.app_context():
        # Run migrations up to and including the category migration
        upgrade(revision="20251005_add_category_to_wizard_step")

        engine = create_engine(temp_db)
        with engine.connect() as conn:
            # Test 1: Can insert steps with same position but different categories
            conn.execute(
                text(
                    """
                    INSERT INTO wizard_step
                        (server_type, category, position, title, markdown, created_at, updated_at)
                    VALUES
                        ('plex', 'pre_invite', 0, 'Pre Step 1', '# Pre', datetime('now'), datetime('now')),
                        ('plex', 'post_invite', 0, 'Post Step 1', '# Post', datetime('now'), datetime('now'))
                    """
                )
            )
            conn.commit()

            # Verify both steps were inserted
            result = conn.execute(
                text("SELECT COUNT(*) FROM wizard_step WHERE position = 0")
            )
            row = result.fetchone()
            assert row is not None
            assert row[0] == 2, "Should allow same position with different categories"

            # Test 2: Cannot insert duplicate (server_type, category, position)
            with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
                conn.execute(
                    text(
                        """
                        INSERT INTO wizard_step
                            (server_type, category, position, title, markdown, created_at, updated_at)
                        VALUES
                            ('plex', 'pre_invite', 0, 'Duplicate', '# Dup', datetime('now'), datetime('now'))
                        """
                    )
                )
            conn.rollback()

            # Test 3: Can insert steps with same server_type and position but different categories
            conn.execute(
                text(
                    """
                    INSERT INTO wizard_step
                        (server_type, category, position, title, markdown, created_at, updated_at)
                    VALUES
                        ('jellyfin', 'pre_invite', 0, 'Jellyfin Pre', '# Pre', datetime('now'), datetime('now')),
                        ('jellyfin', 'post_invite', 0, 'Jellyfin Post', '# Post', datetime('now'), datetime('now'))
                    """
                )
            )
            conn.commit()

            # Verify all steps exist
            result = conn.execute(text("SELECT COUNT(*) FROM wizard_step"))
            row = result.fetchone()
            assert row is not None
            assert row[0] == 4, "Should have 4 total steps"


def test_invitation_delivery_migration_preserves_existing_access_and_journal(
    migration_app, temp_db
):
    """Email metadata must not rewrite invites, library grants, or in-flight linking."""
    with migration_app.app_context():
        upgrade(revision="20261207_emby_connect")
        engine = create_engine(temp_db)
        with engine.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.execute(
                text("""
                    INSERT INTO media_server
                        (id, name, server_type, url, api_key, verified, created_at,
                         allow_downloads, allow_live_tv, allow_mobile_uploads,
                         hide_users_from_login)
                    VALUES (61, 'Emby', 'emby', 'http://emby.invalid', 'test', 1,
                            '2026-12-01', 0, 0, 0, 1)
                """)
            )
            conn.execute(
                text("""
                    INSERT INTO invitation (id, code, used, created, emby_account_mode)
                    VALUES (61, 'PENDING1', 0, '2026-12-01', 'connect'),
                           (62, 'LEGACY12', 0, '2026-12-01', NULL)
                """)
            )
            conn.execute(
                text("""
                    INSERT INTO library (id, name, external_id, enabled, server_id)
                    VALUES (61, 'Movies', 'movie-guid', 1, 61)
                """)
            )
            conn.execute(
                text("""
                    INSERT INTO invitation_server (invite_id, server_id, used)
                    VALUES (61, 61, 0), (62, 61, 0)
                """)
            )
            conn.execute(
                text(
                    "INSERT INTO invite_library (invite_id, library_id) VALUES (61, 61)"
                )
            )
            conn.execute(
                text("""
                    INSERT INTO "user"
                        (id, token, username, email, code, server_id, is_disabled,
                         is_ldap_user)
                    VALUES (61, 'exact-emby-user-id', 'family', 'family@example.com',
                            'PENDING1', 61, 0, 0)
                """)
            )
            conn.execute(
                text("""
                    INSERT INTO emby_connect_onboarding
                        (id, invitation_id, server_id, slot, owner_hash, username,
                         email, connect_email, external_user_id, user_id, state,
                         created_at)
                    VALUES (61, 61, 61, 'single', 'owner-hash', 'family',
                            'family@example.com', 'connect@example.com',
                            'exact-emby-user-id', 61, 'pending', '2026-12-01')
                """)
            )
            expected_journal = conn.execute(
                text("SELECT * FROM emby_connect_onboarding")
            ).all()

        def preserved():
            with engine.connect() as conn:
                assert conn.execute(
                    text(
                        "SELECT id, code, used, emby_account_mode FROM invitation ORDER BY id"
                    )
                ).all() == [(61, "PENDING1", 0, "connect"), (62, "LEGACY12", 0, None)]
                assert conn.execute(
                    text(
                        "SELECT invite_id, server_id, used FROM invitation_server ORDER BY invite_id"
                    )
                ).all() == [(61, 61, 0), (62, 61, 0)]
                assert conn.execute(
                    text("SELECT invite_id, library_id FROM invite_library")
                ).all() == [(61, 61)]
                assert (
                    conn.execute(text("SELECT * FROM emby_connect_onboarding")).all()
                    == expected_journal
                )
                assert (
                    conn.execute(
                        text('SELECT token FROM "user" WHERE id=61')
                    ).scalar_one()
                    == "exact-emby-user-id"
                )
                assert not conn.execute(text("PRAGMA foreign_key_check")).all()

        upgrade(revision="20261208_invitation_delivery")
        preserved()
        with engine.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys=ON"))
            assert not conn.execute(
                text("SELECT * FROM invitation_email_attempt")
            ).all()
            conn.execute(
                text("""
                INSERT INTO invitation (id, code, used, created)
                VALUES (63, 'DELETE12', 0, '2026-12-08')
            """)
            )
            conn.execute(
                text("""
                INSERT INTO invitation_email_attempt (request_key, invitation_id, created_at)
                VALUES ('delete-key', 63, '2026-12-08'), ('preserve-key', 61, '2026-12-08')
            """)
            )
            conn.execute(text("DELETE FROM invitation WHERE id=63"))
            assert conn.execute(
                text("SELECT request_key FROM invitation_email_attempt")
            ).all() == [("preserve-key",)]
            assert conn.execute(
                text("""
                    SELECT recipient_name, recipient_email, private_note, creation_key,
                           email_status, email_request_key, email_attempted_at,
                           email_sent_at, email_error FROM invitation
                """)
            ).all() == [(None,) * 9, (None,) * 9]
            conn.execute(
                text("""
                    UPDATE invitation SET recipient_name='Private label',
                        recipient_email='family@example.com', private_note='Private note',
                        creation_key='deduplicate', email_status='sent',
                        email_request_key='sent-key', email_sent_at='2026-12-08'
                    WHERE id=61
                """)
            )
        downgrade(revision="20261207_emby_connect")
        preserved()
        with engine.connect() as conn:
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(invitation)"))
            }
            assert "recipient_email" not in columns and "email_status" not in columns
            assert not conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='invitation_email_attempt'"
                )
            ).all()
        upgrade(revision="20261208_invitation_delivery")
        preserved()
        engine.dispose()


def test_diagnostic_email_migration_preserves_invitations_and_delivery_history(
    migration_app, temp_db
):
    """Rollback removes diagnostics while preserving invitation and send history."""
    with migration_app.app_context():
        upgrade(revision="20261208_invitation_delivery")
        engine = create_engine(temp_db)
        with engine.begin() as conn:
            conn.execute(
                text("""
                INSERT INTO invitation
                    (id, code, used, created, recipient_name, recipient_email,
                     private_note, creation_key, email_status, email_request_key,
                     email_attempted_at, email_sent_at)
                VALUES (71, 'KEEPEMAIL', 0, '2026-12-08', 'Private label',
                        'family@example.com', 'Private note', 'create-key', 'sent',
                        'send-key', '2026-12-08', '2026-12-08')
            """)
            )
            conn.execute(
                text("""
                INSERT INTO invitation_email_attempt
                    (request_key, invitation_id, created_at)
                VALUES ('send-key', 71, '2026-12-08')
            """)
            )
            conn.execute(
                text("""
                INSERT INTO settings (key, value)
                VALUES ('invitation_mail_password', 'encrypted-smtp-secret')
            """)
            )
            queries = (
                text("SELECT * FROM invitation"),
                text(
                    "SELECT request_key, invitation_id, created_at FROM invitation_email_attempt"
                ),
                text("SELECT * FROM settings"),
                text('SELECT * FROM "user"'),
            )
            existing = [conn.execute(query).all() for query in queries]

        def preserved():
            with engine.connect() as conn:
                for query, rows in zip(queries, existing, strict=True):
                    assert conn.execute(query).all() == rows
                assert not conn.execute(text("PRAGMA foreign_key_check")).all()

        upgrade(revision="20261208_invitation_email_test")
        preserved()
        with engine.begin() as conn:
            assert conn.execute(
                text("SELECT sender, message_id FROM invitation_email_attempt")
            ).all() == [(None, None)]
            conn.execute(
                text("""
                UPDATE invitation_email_attempt SET sender='original@example.com',
                    message_id='<original-message@example.com>' WHERE request_key='send-key'
            """)
            )
            assert not conn.execute(text("SELECT * FROM invitation_email_test")).all()
            assert not conn.execute(
                text("PRAGMA foreign_key_list(invitation_email_test)")
            ).all()
            conn.execute(
                text("""
                INSERT INTO invitation_email_test
                    (request_key, created_at, recipient, sender, message_id, state, stage, smtp_code,
                     smtp_host, smtp_port, smtp_security)
                VALUES ('test-key', '2026-12-08', 'me@example.com', 'sender@example.com',
                        '<test-message@example.com>', 'sent', 'accepted', 250,
                        'smtp.example.com', 587, 'starttls')
            """)
            )
        with engine.begin() as conn, pytest.raises(IntegrityError, match="UNIQUE"):
            conn.execute(
                text("""
                    INSERT INTO invitation_email_test
                        (request_key, created_at, recipient, sender, message_id, state, stage,
                         smtp_host, smtp_port, smtp_security)
                    VALUES ('test-key', '2026-12-08', 'other@example.com', 'sender@example.com',
                            '<second@example.com>', 'sending', 'connecting',
                            'smtp.example.com', 465, 'ssl')
                """)
            )
        preserved()
        downgrade(revision="20261208_invitation_delivery")
        preserved()
        with engine.connect() as conn:
            assert not conn.execute(
                text("""
                SELECT name FROM sqlite_master
                WHERE type='table' AND name='invitation_email_test'
            """)
            ).all()
        upgrade(revision="20261208_invitation_email_test")
        preserved()
        with engine.connect() as conn:
            assert not conn.execute(text("SELECT * FROM invitation_email_test")).all()
        engine.dispose()


def test_user_server_invite_migration_preserves_existing_data(migration_app, temp_db):
    """Provenance upgrades preserve grants; rollback removes only new metadata."""
    with migration_app.app_context():
        upgrade(revision="20261208_invitation_email_test")
        engine = create_engine(temp_db)
        with engine.begin() as conn:
            conn.execute(
                text("""
                INSERT INTO media_server
                    (id, name, server_type, url, api_key, verified, created_at,
                     allow_downloads, allow_live_tv, allow_mobile_uploads, hide_users_from_login)
                VALUES (81, 'Destination Emby', 'emby', 'http://emby.invalid', 'test',
                        1, '2026-12-08', 0, 0, 0, 1)
            """)
            )
            conn.execute(
                text("""
                INSERT INTO "user" (id, token, username, email, code, is_disabled, is_ldap_user)
                VALUES (81, 'source-token', 'family', 'family@example.com', 'SOURCE81', 0, 0)
            """)
            )
            conn.execute(
                text("""
                INSERT INTO invitation (id, code, used, created, recipient_email, creation_key)
                VALUES (81, 'OLDINV81', 0, '2026-12-08', 'family@example.com', 'create-81')
            """)
            )
            conn.execute(
                text(
                    "INSERT INTO library (id, name, external_id, enabled, server_id) VALUES (81, 'Movies', 'movies-81', 1, 81)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO invitation_server (invite_id, server_id, used) VALUES (81, 81, 0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO invite_library (invite_id, library_id) VALUES (81, 81)"
                )
            )
            conn.execute(
                text("""
                INSERT INTO invitation_email_attempt (request_key, invitation_id, created_at, sender, message_id)
                VALUES ('send-81', 81, '2026-12-08', 'sender@example.com', '<mail-81@example.com>')
            """)
            )
            queries = (
                text(
                    "SELECT id, code, used, created, recipient_email, creation_key FROM invitation WHERE id=81"
                ),
                text("SELECT * FROM invitation_server"),
                text("SELECT * FROM invite_library"),
                text("SELECT * FROM invitation_email_attempt"),
                text('SELECT * FROM "user" WHERE id=81'),
            )
            expected = [conn.execute(query).all() for query in queries]

        def preserved():
            with engine.connect() as conn:
                for query, rows in zip(queries, expected, strict=True):
                    assert conn.execute(query).all() == rows
                assert not conn.execute(text("PRAGMA foreign_key_check")).all()

        upgrade(revision="20261208_user_server_invites")
        preserved()
        with engine.begin() as conn:
            assert conn.execute(
                text(
                    "SELECT source_user_id, source_invite_key FROM invitation WHERE id=81"
                )
            ).one() == (None, None)
            conn.execute(
                text(
                    "UPDATE invitation SET source_user_id=81, source_invite_key='81:81' WHERE id=81"
                )
            )
        with engine.begin() as conn:
            conn.execute(
                text("""
                INSERT INTO invitation_source_action (request_key, invitation_id, source_user_id)
                VALUES ('action-81', 81, 81)
            """)
            )
        with engine.begin() as conn, pytest.raises(IntegrityError, match="UNIQUE"):
            conn.execute(
                text("""
                INSERT INTO invitation (id, code, used, created, source_user_id, source_invite_key)
                VALUES (82, 'DUPLCT82', 0, '2026-12-08', 81, '81:81')
            """)
            )
        preserved()
        with engine.begin() as conn, pytest.raises(IntegrityError, match="UNIQUE"):
            conn.execute(
                text("""
                INSERT INTO invitation_source_action (request_key, invitation_id, source_user_id)
                VALUES ('action-81', 81, 81)
            """)
            )
        downgrade(revision="20261208_invitation_email_test")
        preserved()
        with engine.connect() as conn:
            assert not conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='invitation_source_action'"
                )
            ).all()
            columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(invitation)"))
            }
            assert (
                "source_user_id" not in columns and "source_invite_key" not in columns
            )
        upgrade(revision="20261208_user_server_invites")
        preserved()
        with engine.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys=ON"))
            assert not conn.execute(
                text("SELECT * FROM invitation_source_action")
            ).all()
            conn.execute(
                text("""
                INSERT INTO invitation_source_action (request_key, invitation_id, source_user_id)
                VALUES ('action-81', 81, 81)
            """)
            )
            conn.execute(
                text(
                    "UPDATE invitation SET source_user_id=81, source_invite_key='81:81' WHERE id=81"
                )
            )
            conn.execute(text('DELETE FROM "user" WHERE id=81'))
            assert conn.execute(
                text("SELECT source_user_id, code FROM invitation WHERE id=81")
            ).one() == (None, "OLDINV81")
            assert (
                conn.execute(
                    text("SELECT count(*) FROM invite_library WHERE invite_id=81")
                ).scalar_one()
                == 1
            )
            assert not conn.execute(text("PRAGMA foreign_key_check")).all()
            conn.execute(text("DELETE FROM invitation WHERE id=81"))
            assert conn.execute(
                text(
                    "SELECT request_key, invitation_id, source_user_id FROM invitation_source_action"
                )
            ).all() == [("action-81", None, 81)]
            assert not conn.execute(text("PRAGMA foreign_key_check")).all()
        engine.dispose()


def test_emby_lan_visibility_migration_preserves_existing_invites_users_and_grants(
    migration_app, temp_db
):
    """Only future invitations adopt the hidden default; old grants survive rollback."""
    with migration_app.app_context():
        upgrade(revision="20261208_user_server_invites")
        engine = create_engine(temp_db)
        with engine.begin() as conn:
            conn.execute(
                text("""
                INSERT INTO media_server
                    (id, name, server_type, url, api_key, verified, created_at,
                     allow_downloads, allow_live_tv, allow_mobile_uploads, hide_users_from_login)
                VALUES (91, 'Existing Emby', 'emby', 'http://emby.invalid', 'test', 1,
                        '2026-12-08', 0, 0, 0, 0),
                       (92, 'Existing Jellyfin', 'jellyfin', 'http://jf.invalid', 'test', 1,
                        '2026-12-08', 0, 0, 0, 0)
            """)
            )
            conn.execute(
                text("""
                INSERT INTO "user" (id, token, username, code, server_id, is_disabled, is_ldap_user)
                VALUES (91, 'exact-remote-id', 'household', 'LEGACY91', 91, 0, 0)
            """)
            )
            conn.execute(
                text("""
                INSERT INTO invitation (id, code, used, created, emby_account_mode, source_user_id, source_invite_key)
                VALUES (91, 'LEGACY91', 0, '2026-12-08', 'optional', 91, '91:91')
            """)
            )
            conn.execute(
                text(
                    "INSERT INTO invitation_server (invite_id, server_id, used) VALUES (91, 91, 0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO library (id, name, external_id, enabled, server_id) VALUES (91, 'Movies', 'movies-91', 1, 91)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO invite_library (invite_id, library_id) VALUES (91, 91)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO invitation_source_action (request_key, invitation_id, source_user_id) VALUES ('action-91', 91, 91)"
                )
            )
            queries = [
                text(
                    "SELECT id, code, used, created, emby_account_mode, source_user_id, source_invite_key FROM invitation"
                ),
                text("SELECT id, server_type, hide_users_from_login FROM media_server"),
                text('SELECT * FROM "user"'),
                text("SELECT * FROM invitation_server"),
                text("SELECT * FROM invite_library"),
                text("SELECT * FROM invitation_source_action"),
            ]
            expected = [conn.execute(query).all() for query in queries]

        def preserved():
            with engine.connect() as conn:
                for query, rows in zip(queries, expected, strict=True):
                    assert conn.execute(query).all() == rows
                assert not conn.execute(text("PRAGMA foreign_key_check")).all()

        upgrade(revision="20261208_emby_lan_visibility")
        preserved()
        with engine.begin() as conn:
            assert conn.execute(
                text("SELECT emby_hide_users_from_lan FROM media_server ORDER BY id")
            ).all() == [(1,), (1,)]
            assert (
                conn.execute(
                    text("SELECT emby_lan_visibility FROM invitation")
                ).scalar_one()
                is None
            )
            conn.execute(
                text("UPDATE media_server SET emby_hide_users_from_lan=0 WHERE id=91")
            )
            conn.execute(
                text("UPDATE invitation SET emby_lan_visibility=:snapshot WHERE id=91"),
                {"snapshot": '{"91":false}'},
            )
        preserved()
        downgrade(revision="20261208_user_server_invites")
        preserved()
        with engine.connect() as conn:
            server_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(media_server)"))
            }
            invite_columns = {
                row[1] for row in conn.execute(text("PRAGMA table_info(invitation)"))
            }
            assert "emby_hide_users_from_lan" not in server_columns
            assert "emby_lan_visibility" not in invite_columns
        upgrade(revision="20261208_emby_lan_visibility")
        preserved()
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT emby_lan_visibility FROM invitation")
                ).scalar_one()
                is None
            )
        engine.dispose()


def test_connect_diagnostics_migration_preserves_existing_setup_journal(
    migration_app, temp_db
):
    """Diagnostics are nullable additions; rollback keeps all provisioning evidence."""
    with migration_app.app_context():
        upgrade(revision="20261208_emby_lan_visibility")
        engine = create_engine(temp_db)
        with engine.begin() as conn:
            conn.execute(
                text("""
                INSERT INTO media_server
                    (id, name, server_type, url, api_key, verified, created_at,
                     allow_downloads, allow_live_tv, allow_mobile_uploads, hide_users_from_login)
                VALUES (101, 'Emby', 'emby', 'http://unused.invalid', 'test', 1,
                        '2026-12-08', 0, 0, 0, 0)
            """)
            )
            conn.execute(
                text("""
                INSERT INTO invitation (id, code, used, created, server_id, emby_account_mode, emby_lan_visibility)
                VALUES (101, 'CHECK101', 0, '2026-12-08', 101, 'connect', :visibility)
            """),
                {"visibility": '{"101":true}'},
            )
            conn.execute(
                text("""
                INSERT INTO "user" (id, token, username, code, server_id, is_disabled, is_ldap_user)
                VALUES (101, 'exact-remote-id', 'family', 'CHECK101', 101, 0, 0)
            """)
            )
            conn.execute(
                text("""
                INSERT INTO emby_connect_onboarding
                    (id, invitation_id, server_id, slot, owner_hash, username, email,
                     connect_email, external_user_id, user_id, state, connect_name, locked_at, created_at)
                VALUES (101, 101, 101, 'single', 'browser-owner', 'family', 'family@example.com',
                        'connect@example.com', 'exact-remote-id', 101, 'pending', 'family-connect',
                        '2026-12-08 10:00:00', '2026-12-08 09:00:00')
            """)
            )
            journal_query = text(
                "SELECT id, invitation_id, server_id, slot, owner_hash, username, email, "
                "connect_email, external_user_id, user_id, state, connect_name, locked_at, created_at "
                "FROM emby_connect_onboarding"
            )
            queries = [
                journal_query,
                text("SELECT * FROM invitation"),
                text('SELECT * FROM "user"'),
                text("SELECT * FROM media_server"),
            ]
            expected = [conn.execute(query).all() for query in queries]

        fields = {
            "diagnostic_stage",
            "diagnostic_code",
            "diagnostic_http_status",
            "diagnostic_at",
            "last_checked_at",
            "link_is_pending",
            "link_is_new_user_invitation",
            "connect_pin_secret",
            "connect_pin_created_at",
            "connect_verified_at",
        }

        def preserved():
            with engine.connect() as conn:
                for query, rows in zip(queries, expected, strict=True):
                    assert conn.execute(query).all() == rows
                assert not conn.execute(text("PRAGMA foreign_key_check")).all()

        upgrade(revision="20261208_connect_checks")
        preserved()
        with engine.begin() as conn:
            columns = {
                row[1]
                for row in conn.execute(
                    text("PRAGMA table_info(emby_connect_onboarding)")
                )
            }
            assert fields <= columns
            assert (
                conn.execute(
                    text(
                        "SELECT diagnostic_stage, diagnostic_code, diagnostic_http_status, diagnostic_at, last_checked_at, link_is_pending, link_is_new_user_invitation, connect_pin_secret, connect_pin_created_at, connect_verified_at FROM emby_connect_onboarding"
                    )
                ).one()
                == (None,) * 10
            )
            conn.execute(
                text("""
                UPDATE emby_connect_onboarding
                SET diagnostic_stage='verify_link', diagnostic_code='http', diagnostic_http_status=401,
                    diagnostic_at='2026-12-08 10:01:00', last_checked_at='2026-12-08 10:02:00',
                    link_is_pending=1, link_is_new_user_invitation=0,
                    connect_pin_secret='encrypted-test-value', connect_pin_created_at='2026-12-08 10:03:00',
                    connect_verified_at='2026-12-08 10:04:00'
                WHERE id=101
            """)
            )
        preserved()
        downgrade(revision="20261208_emby_lan_visibility")
        preserved()
        with engine.connect() as conn:
            columns = {
                row[1]
                for row in conn.execute(
                    text("PRAGMA table_info(emby_connect_onboarding)")
                )
            }
            assert fields.isdisjoint(columns)
        upgrade(revision="20261208_connect_checks")
        preserved()
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text(
                        "SELECT diagnostic_stage, diagnostic_code, diagnostic_http_status, diagnostic_at, last_checked_at, link_is_pending, link_is_new_user_invitation, connect_pin_secret, connect_pin_created_at, connect_verified_at FROM emby_connect_onboarding"
                    )
                ).one()
                == (None,) * 10
            )
        engine.dispose()


def test_existing_connect_migration_preserves_completed_invites_and_users(
    migration_app, temp_db
):
    """Adding/reverting setup links never reopens or rewrites old account history."""
    with migration_app.app_context():
        upgrade(revision="20261208_connect_checks")
        engine = create_engine(temp_db)
        with engine.begin() as conn:
            conn.execute(
                text("""
                INSERT INTO media_server
                    (id, name, server_type, url, api_key, verified, created_at,
                     allow_downloads, allow_live_tv, allow_mobile_uploads, hide_users_from_login)
                VALUES (101, 'Emby', 'emby', 'http://unused.invalid', 'test', 1,
                        '2026-12-08', 0, 0, 0, 0)
            """)
            )
            conn.execute(
                text("""
                INSERT INTO invitation (id, code, used, created, server_id, emby_account_mode, emby_lan_visibility)
                VALUES (101, 'CHECK101', 0, '2026-12-08', 101, 'connect', :visibility)
            """),
                {"visibility": '{"101":true}'},
            )
            conn.execute(
                text("""
                INSERT INTO "user" (id, token, username, code, server_id, is_disabled, is_ldap_user)
                VALUES (101, 'exact-remote-id', 'family', 'CHECK101', 101, 0, 0)
            """)
            )
            conn.execute(
                text("""
                INSERT INTO emby_connect_onboarding
                    (id, invitation_id, server_id, slot, owner_hash, username, email,
                     connect_email, external_user_id, user_id, state, connect_name, locked_at, created_at)
                VALUES (101, 101, 101, 'single', 'browser-owner', 'family', 'family@example.com',
                        'connect@example.com', 'exact-remote-id', 101, 'local_complete', NULL,
                        '2026-12-08 10:00:00', '2026-12-08 09:00:00')
            """)
            )
            journal_query = text(
                "SELECT id, invitation_id, server_id, slot, owner_hash, username, email, "
                "connect_email, external_user_id, user_id, state, connect_name, locked_at, created_at "
                "FROM emby_connect_onboarding"
            )
            queries = [
                journal_query,
                text("SELECT * FROM invitation"),
                text('SELECT * FROM "user"'),
                text("SELECT * FROM media_server"),
            ]
            expected = [conn.execute(query).all() for query in queries]

        new_tables = {
            "emby_connect_setup",
            "emby_connect_setup_action",
            "emby_connect_setup_mail",
        }

        def preserved():
            with engine.connect() as conn:
                for query, rows in zip(queries, expected, strict=True):
                    assert conn.execute(query).all() == rows
                assert not conn.execute(text("PRAGMA foreign_key_check")).all()

        upgrade(revision="20261208_existing_connect")
        preserved()
        with engine.begin() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                )
            }
            assert new_tables <= tables
            for name in new_tables:
                assert (
                    conn.execute(text(f"SELECT count(*) FROM {name}")).scalar_one() == 0  # noqa: S608 -- fixed table names above
                )
            conn.execute(
                text("""
                INSERT INTO emby_connect_setup
                    (id,code,user_id,server_id,external_user_id,username,email,state,created_at,expires_at,connect_email,active_key)
                VALUES (101,:code,101,101,'exact-remote-id','family','family@example.com',
                    'connect_details','2026-12-08','2026-12-15','','target-key')
            """),
                {"code": "a" * 64},
            )
            conn.execute(
                text("""
                INSERT INTO emby_connect_setup_action (request_key,user_id,setup_id)
                VALUES ('durable-action',101,101)
            """)
            )
        preserved()
        # Removing only the new feature removes its authorizations, not the local account.
        downgrade(revision="20261208_connect_checks")
        preserved()
        with engine.connect() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                )
            }
            assert new_tables.isdisjoint(tables)
        upgrade(revision="20261208_existing_connect")
        preserved()
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT count(*) FROM emby_connect_setup")
                ).scalar_one()
                == 0
            )
        engine.dispose()
