from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, inspect

from app.services import audit, portal_auth
from tests import test_portal_auth as fixtures
from tests.test_migrations import migration_app, temp_db  # noqa: F401
from tests.test_portal_login import _challenge

approved = fixtures.approved
mailbox = fixtures.mailbox


def test_login_activity_private_and_redacted(app, admin_client, approved, mailbox):
    member = app.test_client()
    code, token = _challenge(member, mailbox)
    member.get("/account/confirm", query_string={"token": token})
    assert audit.Event.query.count() == 1
    member.post(
        "/account/code",
        data={"code": "wrong"},
        headers={
            "User-Agent": "Firefox/123 (Windows) some-secret",
            "X-Forwarded-For": "203.0.113.1",
        },
    )
    assert member.post("/account/code", data={"code": code}).status_code == 303
    assert member.get("/admin/activity").status_code != 200
    assert member.post("/admin/activity", data={"days": "7"}).status_code != 303
    assert audit.retention() == 90
    member.get("/account")
    member.post("/account/password", data={"password": "sensitive-password"})
    member.post("/account/logout")
    response = admin_client.get("/admin/activity")
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    for value in (
        "Code sign-in",
        "Firefox",
        "Windows",
        "Invalid or expired code",
        "Password change",
        "Portal opened",
        "Sign-out",
        approved.username,
    ):
        assert value in response.text
    for value in (
        token,
        code,
        "sensitive-password",
        "some-secret",
        "203.0.113.1",
        fixtures.EMAIL,
        "private-key",
    ):
        assert value not in response.text
    assert "Code sign-in" in admin_client.get(f"/user/{approved.id}/details").text
    assert (
        "/admin/activity"
        in admin_client.get("/home", headers={"HX-Request": "true"}).text
    )


def test_denials_and_alerts(app, session, mailbox, admin_client):
    user = fixtures._user()
    session.add(user)
    session.commit()
    visitor = app.test_client()
    denied = visitor.post("/account", data={"email": fixtures.EMAIL})
    for i in range(4):
        assert (
            visitor.post("/account", data={"email": f"unknown{i}@example.org"}).data
            == denied.data
        )
    page = admin_client.get("/admin/activity?category=Portal&outcome=Blocked")
    assert "No active approval" in page.text and "Email not recognized" in page.text
    assert "5 failed or blocked" in page.text and "unknown0" not in page.text
    scoped = admin_client.get(f"/admin/activity?user={user.id}")
    assert (
        "No active approval" in scoped.text
        and "Email not recognized" not in scoped.text
    )
    assert "No events found" in admin_client.get("/admin/activity?q=%25").text
    assert "No events found" in admin_client.get("/admin/activity?outcome=Success").text


@pytest.mark.parametrize("state", ["sent", "error"])
def test_mail_outcome(app, client, approved, monkeypatch, state):
    monkeypatch.setattr(
        portal_auth.invitation_email,
        "settings",
        lambda: {
            "enabled": "true",
            "host": "smtp.example.org",
            "from_email": "sender@example.org",
            "public_url": "https://media.example.org",
        },
    )
    monkeypatch.setattr(
        portal_auth.invitation_email,
        "_deliver",
        lambda *args: SimpleNamespace(state=state, stage="smtp"),
    )
    client.post("/account", data={"email": fixtures.EMAIL})
    event = audit.Event.query.one()
    assert event.outcome == ("Success" if state == "sent" else "Failed")
    assert event.users == [approved]


def test_admin_retention_and_paging(app, admin_client, approved, session):
    for _i in range(31):
        audit.record("Portal", "Test", [approved], staged=True)
    session.commit()
    assert "Previous" in admin_client.get("/admin/activity?page=2&q=test").text
    assert admin_client.post("/admin/activity", data={"days": "0"}).status_code == 400
    assert admin_client.post("/admin/activity", data={"days": "7"}).status_code == 303
    assert audit.retention() == 7
    audit.Event.query.filter_by(action="Test").update(
        {"occurred": datetime.now(UTC) - timedelta(days=8)}
    )
    session.commit()
    audit.prune(app)
    assert audit.Event.query.one().actor == "Admin · testadmin"
    assert session.execute(audit.subjects.select()).all() == []


def test_audit_migration(migration_app, temp_db):  # noqa: F811
    with migration_app.app_context():
        upgrade(revision="20261219_activity_log")
        engine = create_engine(temp_db)
        tables = {"audit_event", "audit_subject"}
        assert tables <= set(inspect(engine).get_table_names())
        downgrade(revision="20261218_portal_devices")
        assert tables.isdisjoint(inspect(engine).get_table_names())
        engine.dispose()


def test_separate_approvals_conflict_and_merge_history(
    admin_client, app, mailbox, session
):
    from tests.test_account_merge import review

    emby, jellyfin = fixtures._user("emby"), fixtures._user()
    session.add_all([emby, jellyfin])
    session.flush()
    portal_auth.grant_portal([emby, jellyfin], True)
    session.commit()
    app.test_client().post("/account", data={"email": fixtures.EMAIL})
    assert not mailbox
    assert audit.Event.query.one().reason == "Conflicting approvals"
    data = review(admin_client, emby, jellyfin)
    assert admin_client.post("/users/merge", data=data).status_code == 303
    merged = audit.Event.query.filter_by(action="Accounts merged").one()
    assert {u.id for u in merged.users} == {emby.id, jellyfin.id}
    assert merged.actor == "Admin · testadmin"
    assert (
        admin_client.post(
            f"/user/{jellyfin.id}/portal",
            data={"action": "revoke", "binding": portal_auth.user_binding(jellyfin)},
        ).status_code
        == 200
    )
    page = admin_client.get(f"/admin/activity?user={emby.id}")
    assert "Portal revoked" in page.text and "Accounts merged" in page.text
    assert data["review"] not in page.text


def test_staged_changes_roll_back_with_their_event(session, approved):
    audit.record("Administration", "User edited", [approved], staged=True)
    session.flush()
    session.rollback()
    assert audit.Event.query.count() == 0
