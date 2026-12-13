"""Member links, reference guides and migration boundaries."""

from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, inspect, text

from app.models import Connection, WizardStep
from app.services import announcements, portal_auth
from tests.test_migrations import migration_app, temp_db  # noqa: F401
from tests.test_portal_actions import _login
from tests.test_portal_auth import _user


def test_service_scope_and_live_guides(client, app, session, monkeypatch):
    monkeypatch.setattr(portal_auth, "portal_available", lambda: True)
    emby, other = _user("emby"), _user("jellyfin")
    emby.server.external_url = "https://watch.example.org"
    emby.server.connections.append(
        Connection(
            name="Seerr",
            connection_type="overseerr",
            url="https://request.example.org",
            api_key="do-not-share",
        )
    )
    other.server.external_url = "https://hidden.example.org"
    article = WizardStep(
        server_type="emby",
        position=1,
        visibility="both",
        title="Family guide",
        markdown="Open **{{ external_url }}**",
    )
    session.add_all(
        [
            emby,
            other,
            article,
            WizardStep(server_type="emby", position=2, markdown="Invitation only"),
        ]
    )
    session.flush()
    portal_auth.grant_portal([emby], True)
    session.commit()
    path = f"/account/guide/{emby.id}"
    assert client.get(path).status_code == 403
    _login(client, emby)
    page = client.get("/account")
    assert path in page.text
    assert "Reset Plex password" not in page.text
    assert 'href="https://request.example.org"' in page.text
    assert 'href="https://watch.example.org"' in page.text
    assert "do-not-share" not in page.text and "hidden.example.org" not in page.text
    assert client.get(f"/account/guide/{other.id}").status_code == 404
    guide = client.get(path)
    assert guide.headers["Cache-Control"] == "no-store"
    assert (
        "Family guide" in guide.text
        and "<strong>https://watch.example.org</strong>" in guide.text
    )
    assert "Invitation only" not in guide.text and "private-key" not in guide.text
    article.visibility = "onboarding"
    session.commit()
    assert "Family guide" not in client.get(path).text
    portal_auth.grant_portal([emby], False)
    session.commit()
    assert client.get(path).status_code == 403


def test_plex_contact_for_notice_and_guide(client, session, monkeypatch):
    monkeypatch.setattr(portal_auth, "portal_available", lambda: True)
    plex = _user("plex")
    session.add(plex)
    session.flush()
    portal_auth.grant_portal([plex], True)
    session.commit()
    _login(client, plex)
    home = client.get("/account").text
    assert "Manage Plex account" in home and "Open Plex" in home
    assert "password-dialog-" not in home and "Copy address" not in home
    guide = client.get(f"/account/guide/{plex.id}")
    assert "Get the app" in guide.text and "Manage Plex account" in guide.text
    for html in (home, guide.text):
        assert html.count('href="https://app.plex.tv/auth#?resetPassword"') == 1
        assert "Reset Plex password" in html
    grant = session.get(portal_auth.PortalGrant, plex.id)
    grant.contact_email = "alternative@example.org"
    portal_auth.grant_portal([plex], True)
    session.commit()
    assert list(announcements.audience(None)[0]) == ["alternative@example.org"]
    assert client.get(f"/account/guide/{plex.id}").status_code == 403


def test_hub_migration(migration_app, temp_db):  # noqa: F811
    with migration_app.app_context():
        upgrade(revision="20261220_announcements")
        engine = create_engine(temp_db)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO wizard_step (server_type,position,markdown,category,created_at,updated_at) VALUES ('plex',1234,'invite','post_invite',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
                )
            )
        upgrade(revision="20261221_member_hub")
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT visibility FROM wizard_step WHERE position=1234")
                ).scalar_one()
                == "onboarding"
            )
        downgrade(revision="20261220_announcements")
        for table, column in (
            ("wizard_step", "visibility"),
            ("portal_grant", "contact_email"),
        ):
            assert column not in {
                col["name"] for col in inspect(engine).get_columns(table)
            }
        engine.dispose()
