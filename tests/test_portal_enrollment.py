"""Only fresh Hub sessions may start or continue enrollment."""
# ruff: noqa: F811

from app.services import enrollment, portal_auth
from tests.test_portal_auth import _login, approved, mailbox  # noqa: F401
from tests.test_service_enrollment import library  # noqa: F401
from tests.test_shared_login import ALTERNATE, EMAIL, _review, pair  # noqa: F401


def test_enrollment_rechecks_mode_and_session(client, approved, mailbox, library):
    _login(client, mailbox)
    path = f"/account/services/{library.server_id}/enroll"
    assert b"More services" not in client.get("/account").data
    enrollment.save_policy(library.server, mode="self", libraries=[library.id])
    assert b"Set up Emby" in client.get("/account").data
    assert client.post(path, data={"mode": "request"}).location.endswith(
        "#more-services"
    )
    assert not enrollment.Enrollment.query.count()
    with client.session_transaction() as state:
        state["portal"]["restored"] = True
    assert b"Verify your email to continue" in client.get("/account").data
    assert client.post(path, data={"mode": "self"}).status_code == 403
    assert not enrollment.Enrollment.query.count()


def test_member_can_resume_setup_only_after_verification(
    client, approved, mailbox, library, app
):
    _login(client, mailbox)
    enrollment.save_policy(library.server, mode="self", libraries=[library.id])
    result = client.post(
        f"/account/services/{library.server_id}/enroll", data={"mode": "self"}
    )
    row = enrollment.Enrollment.query.one()
    assert result.status_code == 303
    assert result.location == f"/j/{row.invitation.code}"
    home = client.get("/account").data
    assert b"Continue setup" in home and row.invitation.code.encode() not in home
    path = f"/account/services/{row.id}/continue"
    assert client.post(path).location == result.location
    assert app.test_client().post(path).status_code == 403
    with client.session_transaction() as state:
        state["portal"]["restored"] = True
    assert client.post(path).status_code == 403


def test_approved_shared_login_can_resume_with_original_email(
    admin_client, pair, library
):
    _review(admin_client, pair, pair[0])
    library.server.server_type = "plex"
    enrollment.save_policy(library.server, mode="request", libraries=[library.id])
    row = enrollment.enroll(portal_auth.approved_accounts(EMAIL), library.server_id)
    enrollment.decide(row, True)
    alternate = portal_auth.approved_accounts(ALTERNATE)
    invite = enrollment.ready_invite(alternate, row.id)
    assert invite.recipient_email.lower() == EMAIL.lower()
