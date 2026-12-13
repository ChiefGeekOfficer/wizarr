from datetime import timedelta

import pytest
from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, inspect

from app.native_models import utcnow
from app.services import announcements as news
from app.services import audit
from app.services.announcements import Delivery, Notice
from tests import test_invitation_email as email
from tests.test_migrations import migration_app, temp_db  # noqa: F401
from tests.test_portal_auth import _user

mail_setup = email.mail_setup
path = "/admin/announcements"
draft = {
    "subject": "Maintenance",
    "body": "Hi!\n\nOutage <script> on Friday.",
    "days": "1",
    "server": "all",
}


@pytest.fixture
def people(session, mail_setup):
    records = []
    for i, address in enumerate(
        [
            "Alice@example.org",
            "alice@example.org",
            "bob@example.org",
            None,
            "invalid",
            "old@example.org",
            "inactive@example.org",
        ]
    ):
        user = _user("emby" if i != 1 else "jellyfin")
        user.username = f"member{i}"
        user.email = address
        records.append(user)
    records[5].expires = utcnow() - timedelta(days=1)
    records[6].is_disabled = True
    session.add_all(records)
    session.commit()
    return records


def preview(client, **overrides):
    data = {**draft, **overrides}
    response = client.post(path, data={**data, "action": "review"})
    assert response.status_code == 200
    assert "<script> on Friday" not in response.text
    return {**data, "action": "send", "proof": email.field(response.text, "proof")}


def test_review_and_private_delivery(admin_client, people, app):
    assert app.test_client().get(path).status_code != 200
    assert app.test_client().post(path, data=draft).status_code != 200
    data = preview(admin_client)
    assert not Notice.query.count() and not email.FakeSMTP.messages
    response = admin_client.post(path, data=data)
    assert response.status_code == 303
    assert admin_client.post(path, data=data).location == response.location
    assert Notice.query.count() == 1 and Delivery.query.count() == 2
    assert not email.FakeSMTP.messages
    assert app.test_client().get(response.location).status_code != 200
    news.dispatch(app)
    news.dispatch(app)
    assert len(email.FakeSMTP.messages) == 2
    for (message, envelope), address in zip(
        email.FakeSMTP.messages, ["Alice@example.org", "bob@example.org"], strict=True
    ):
        assert envelope["to_addrs"] == [address]
        assert message["To"] == address
        assert not message["Cc"] and not message["Bcc"]
        assert message.get_content().strip() == draft["body"]
    assert "Accepted" in admin_client.get(response.location).text
    assert audit.Event.query.filter_by(category="Announcements").count() == 2
    assert news.portal_notices(people[:1])
    admin_client.post(response.location, data={"action": "hide"})
    assert not news.portal_notices(people[:1])


def test_changed_preview_never_sends(admin_client, people, session):
    data = preview(admin_client)
    for field, value in (
        ("subject", "Another"),
        ("days", "7"),
        ("body", "Changed"),
        ("server", str(people[0].server_id)),
        ("proof", "invalid"),
    ):
        assert (
            "Review it again"
            in admin_client.post(path, data={**data, field: value}).text
        )
    people[2].email = "changed@example.org"
    session.commit()
    assert "Review it again" in admin_client.post(path, data=data).text
    assert not Notice.query.count()
    assert (
        "single-line"
        in admin_client.post(path, data={**data, "subject": "test\nBcc: other"}).text
    )


def test_server_scope_recheck_and_cancel(admin_client, people, app, session):
    response = admin_client.post(
        path, data=preview(admin_client, server=str(people[0].server_id))
    )
    assert Delivery.query.count() == 1
    assert news.portal_notices(people[:1]) and not news.portal_notices(people[1:])
    people[0].is_disabled = True
    session.commit()
    news.dispatch(app)
    assert "Skipped" in admin_client.get(response.location).text
    response = admin_client.post(path, data=preview(admin_client, days="0"))
    admin_client.post(response.location, data={"action": "cancel"})
    news.dispatch(app)
    assert not email.FakeSMTP.messages
    assert "Cancelled" in admin_client.get(response.location).text


def test_uncertain_and_interrupted_never_retry(admin_client, people, app, session):
    admin_client.post(path, data=preview(admin_client))
    row = Delivery.query.first()
    row.state = "sending"
    row.changed = utcnow() - timedelta(minutes=20)
    session.commit()
    email.FakeSMTP.failure = "lost"
    news.dispatch(app)
    news.dispatch(app)
    assert len(email.FakeSMTP.connections) == 1
    assert Delivery.query.filter_by(state="unknown").count() == 2


def test_disabled_mail(admin_client):
    assert "Enable invitation email" in admin_client.get(path).text
    admin_client.post(path, data={**draft, "action": "send", "proof": "invalid"})
    assert not Notice.query.count()


def test_migration(migration_app, temp_db):  # noqa: F811
    with migration_app.app_context():
        upgrade(revision="20261220_announcements")
        engine = create_engine(temp_db)
        tables = {"announcement", "announcement_delivery"}
        assert tables <= set(inspect(engine).get_table_names())
        downgrade(revision="20261219_activity_log")
        assert tables.isdisjoint(inspect(engine).get_table_names())
        engine.dispose()


def test_portal_visibility_and_retention(
    admin_client, people, app, session, monkeypatch
):
    from app.services import portal_auth
    from tests.test_portal_actions import _login

    user = people[0]
    portal_auth.grant_portal([user], True)
    session.commit()
    monkeypatch.setattr(portal_auth, "portal_available", lambda: True)
    admin_client.post(path, data=preview(admin_client))
    browser = app.test_client()
    assert "Outage" not in browser.get("/account").text
    _login(browser, user)
    html = browser.get("/account").text
    assert "Outage &lt;script&gt;" in html
    assert "bob@example.org" not in html
    notice = Notice.query.one()
    notice.visible_until = utcnow() - timedelta(hours=1)
    notice.created = utcnow() - timedelta(days=91)
    session.commit()
    assert "Outage" not in browser.get("/account").text
    audit.prune(app)
    assert Notice.query.count() == Delivery.query.count() == 0


def test_template_edit_and_expiry(admin_client, people, app, session):
    review = admin_client.post(
        path, data={**draft, "action": "review", "body": "On [date]"}
    )
    assert "Replace the bracketed" in review.text
    data = preview(admin_client)
    edit = admin_client.post(path, data={**data, "action": "edit"})
    assert "Review announcement" in edit.text
    assert not Notice.query.count()
    admin_client.post(path, data=data)
    Delivery.query.update({"changed": utcnow() - timedelta(days=2)})
    session.commit()
    news.dispatch(app)
    assert Delivery.query.filter_by(state="expired").count() == 2
    assert not email.FakeSMTP.messages
