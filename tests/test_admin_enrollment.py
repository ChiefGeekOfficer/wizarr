"""Exercise the inbox and settings through authenticated HTTP requests."""

import pytest

from app.models import Library
from app.services import enrollment, enrollment_mail
from tests.test_invitation_email import FakeSMTP, field, mail_setup  # noqa: F401
from tests.test_portal_auth import approved  # noqa: F401

SETTINGS = "/admin/enrollment"
INBOX = "/admin/inbox"
HX = {"HX-Target": "tab-body", "HX-Request": "true"}


@pytest.mark.parametrize("path", [SETTINGS, INBOX, INBOX + "/1"])
def test_requires_admin(client, path):
    assert client.get(path).status_code in (302, 401)
    if path != INBOX:
        assert client.post(path).status_code in (302, 401)


@pytest.fixture
def library(session, mail_setup):  # noqa: F811
    lib = Library(server=mail_setup, external_id="movies", name="Movies")
    session.add(lib)
    session.commit()
    return lib


def test_settings(admin_client, library):
    page = admin_client.get(SETTINGS)
    assert page.status_code == 200
    assert 'data-section="enrollment"' in page.text
    server = library.server
    form = {
        "revision": field(page.text, "revision"),
        "recipients": "admin@example.org",
        f"mode_{server.id}": "request",
        f"allow_downloads_{server.id}": "yes",
        f"duration_{server.id}": "30",
    }
    invalid = admin_client.post(SETTINGS, headers=HX, data=form)
    assert invalid.status_code == 400
    assert invalid.headers["X-Settings-Panel"] == "1"
    assert "admin@example.org" in invalid.text
    assert not enrollment_mail.recipients()
    assert enrollment.policy(server)["mode"] == "hidden"
    form[f"libraries_{server.id}"] = str(library.id)
    saved = admin_client.post(SETTINGS, headers=HX, data=form, follow_redirects=True)
    assert "Enrollment settings saved." in saved.text
    assert "PRIVATE-API-KEY" not in saved.text
    policy = enrollment.policy(server)
    assert policy["mode"] == "request"
    assert policy["duration"] == "30"
    assert policy["allow_downloads"] and not policy["allow_live_tv"]
    assert policy["libraries"] == [library.id]
    assert enrollment_mail.recipients() == "admin@example.org"
    assert admin_client.post(SETTINGS, data=form).status_code == 400
    assert (
        admin_client.post(
            SETTINGS, data={"revision": field(saved.text, "revision"), "action": "test"}
        ).status_code
        == 303
    )
    assert len(FakeSMTP.messages) == 1


@pytest.fixture
def pending(library, approved):  # noqa: F811
    enrollment.save_policy(library.server, mode="request", libraries=[library.id])
    return enrollment.enroll([approved], library.server_id)


def test_review(admin_client, pending, session):
    url = f"{INBOX}/{pending.id}"
    assert url in admin_client.get(INBOX).text
    assert url in admin_client.get(INBOX + "?view=delivery").text
    page = admin_client.get(url)
    assert "Approve request" in page.text and "Movies" in page.text
    enrollment_mail.set_recipients("ops@example.org")
    session.commit()
    retry = {"action": "retry", "attempt_id": field(page.text, "attempt_id")}
    assert admin_client.post(url, data=retry).status_code == 303
    assert admin_client.post(url, data=retry).status_code == 400
    assert len(FakeSMTP.messages) == 1
    response = admin_client.post(
        url,
        data={"action": "approve", "revision": field(page.text, "revision")},
        follow_redirects=True,
    )
    assert "Ready for setup" in response.text
    assert pending.invitation.code not in response.text
    assert url not in admin_client.get(INBOX).text
    assert url in admin_client.get(INBOX + "?view=history").text
    assert admin_client.post(url, data={"action": "decline"}).status_code == 400


def test_policy_change(admin_client, pending, library):
    url = f"{INBOX}/{pending.id}"
    revision = field(admin_client.get(url).text, "revision")
    enrollment.save_policy(
        library.server, mode="request", libraries=[library.id], allow_downloads=True
    )
    stale = admin_client.post(url, data={"action": "approve", "revision": revision})
    assert stale.status_code == 400
    assert "Approve request" not in stale.text
    assert not pending.invitation
    assert admin_client.post(url, data={"action": "decline"}).status_code == 303
    assert pending.state == "declined"
