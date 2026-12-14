"""Enrollment mail always uses the fake invitation SMTP transport."""

from datetime import timedelta

import pytest

from app.models import Invitation, Library
from app.native_models import utcnow
from app.services import enrollment, portal_auth
from app.services import enrollment_mail as mail
from app.services.enrollment import Enrollment
from tests.test_invitation_email import FakeSMTP, mail_setup  # noqa: F401
from tests.test_portal_auth import approved  # noqa: F401


@pytest.fixture
def request_row(session, approved, mail_setup):  # noqa: F811
    library = Library(server=mail_setup, external_id="movies", name="Movies")
    session.add(library)
    session.flush()
    enrollment.save_policy(mail_setup, mode="request", libraries=[library.id])
    row = Enrollment(
        source_user_id=approved.id,
        server_id=mail_setup.id,
        server_name=mail_setup.name,
        username=approved.username,
        email=approved.email,
        state="pending",
        binding=portal_auth.account_binding([approved]),
        policy_digest=enrollment._digest(enrollment.policy(mail_setup)),
    )
    session.add(row)
    session.flush()
    return row


def test_admin_recipients(session, mail_setup):  # noqa: F811
    with pytest.raises(ValueError):
        mail.set_recipients("bob@example.org, wrong")
    assert not mail.configured()
    mail.set_recipients("bob@example.org; Bob@example.org\nadmin@example.org")
    session.commit()
    assert mail.configured()
    assert mail.recipients() == "bob@example.org, admin@example.org"
    assert [entry.status for entry in mail.test_recipients()] == ["sent", "sent"]
    for message, _ in FakeSMTP.messages:
        assert "https://invite.example.com/wizarr/admin/inbox" in message.get_content()


def test_delivery_dispatch_once(app, session, request_row):
    mail.set_recipients("admin@example.org, second@example.org")
    mail.notify(request_row, "requested")
    session.commit()
    assert len(FakeSMTP.messages) == 0
    mail.dispatch(app)
    mail.dispatch(app)
    session.expire_all()
    assert [entry.status for entry in mail.attempts(request_row)] == ["sent", "sent"]
    assert len(FakeSMTP.messages) == 2
    for message, envelope in FakeSMTP.messages:
        assert envelope["to_addrs"] == [str(message["To"])]
        assert request_row.email not in str(message)
        assert (
            f"https://invite.example.com/wizarr/admin/inbox/{request_row.id}"
            in message.get_content()
        )


@pytest.mark.parametrize("decision", ["approved", "declined", "self"])
def test_member_notice_excludes_tokens_and_skips_stale_requests(
    app, session, request_row, decision
):
    row = request_row
    mail.set_recipients("admin@example.org")
    mail.notify(row, "requested")
    row.state = decision
    if decision != "declined":
        row.invitation = Invitation(code="PRIVATE-TOKEN")
    mail.notify(row, decision)
    session.commit()
    mail.dispatch(app)
    session.expire_all()
    assert [entry.status for entry in mail.attempts(row)] == ["sent", "skipped"]
    ((message, envelope),) = FakeSMTP.messages
    assert envelope["to_addrs"] == [row.email]
    assert (
        "https://invite.example.com/wizarr/account#more-services"
        in message.get_content()
    )
    assert "PRIVATE-TOKEN" not in str(message)
    assert "admin@example.org" not in str(message)


def test_skip_revoked_member(app, session, request_row):
    row = request_row
    row.state = "declined"
    mail.notify(row, "declined")
    portal_auth.grant_portal([row.source], False)
    session.commit()
    mail.dispatch(app)
    session.expire_all()
    assert mail.attempts(row)[0].status == "skipped"
    assert not FakeSMTP.messages


@pytest.mark.parametrize("failure,status", [("login", "failed"), ("lost", "unknown")])
def test_failed_notification_retries(app, session, request_row, failure, status):
    mail.notify(request_row, "requested")
    session.commit()
    assert request_row.id in session.scalars(mail.failed_ids()).all()
    (first,) = mail.attempts(request_row)
    with pytest.raises(ValueError):
        mail.retry(first.id)
    FakeSMTP.failure = failure
    mail.set_recipients("admin@example.org")
    session.commit()
    (second,) = mail.retry(first.id)
    assert second.status == status
    assert "SENSITIVE" not in second.error
    assert request_row.state == "pending"
    with pytest.raises(ValueError):
        mail.retry(first.id)
    FakeSMTP.failure = None
    mail.dispatch(app)
    assert not FakeSMTP.messages
    (third,) = mail.retry(second.id)
    assert third.status == "sent"
    assert len(mail.attempts(request_row)) == 3
    assert request_row.id not in session.scalars(mail.failed_ids()).all()


def test_interrupted_dispatch_and_superseded_retry(app, session, request_row):
    mail.set_recipients("admin@example.org")
    mail.notify(request_row, "requested")
    (entry,) = mail.attempts(request_row)
    entry.status = "sending"
    entry.claimed_at = utcnow() - timedelta(minutes=15)
    session.commit()
    mail.dispatch(app)
    session.expire_all()
    assert entry.status == "unknown"
    assert entry.retryable
    request_row.state = "declined"
    session.commit()
    assert not entry.retryable
    with pytest.raises(ValueError):
        mail.retry(entry.id)
    assert not FakeSMTP.messages


def test_seerr_review_notifies_admin_once(app, session, approved, mail_setup):  # noqa: F811
    from app.services import seerr_reviews

    mail.set_recipients("admin@example.org")
    session.commit()
    for _ in range(2):
        seerr_reviews.enqueue([approved], approved.email, "http://seerr:5055")
    row = seerr_reviews.pending([approved])
    mail.dispatch(app)
    session.expire_all()
    assert len(FakeSMTP.messages) == 1
    message, envelope = FakeSMTP.messages[0]
    assert envelope["to_addrs"] == ["admin@example.org"]
    assert "Seerr" in message["Subject"]
    assert f"/admin/inbox/{row.id}" in message.get_content()
    assert approved.email not in str(message)
    assert mail.attempts(row)[0].status == "sent"
