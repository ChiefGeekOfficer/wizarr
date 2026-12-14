"""Enrollment notifications. Store delivery status, never credentials or message bodies."""

import re
from datetime import timedelta

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import Settings
from app.native_models import utcnow
from app.services import audit, invitation_email, portal_auth

_KEY = "enrollment_admin_recipients_private"
_EVENTS = {
    "requested": "pending",
    "seerr": "seerr_review",
    "approved": "approved",
    "declined": "declined",
    "self": "self",
}
_UNKNOWN = (
    "Delivery could not be confirmed. Check whether the email arrived before retrying."
)
_CONFIG = "Check Invitation email settings and the public HTTPS URL."


class EnrollmentMail(db.Model):
    __tablename__ = "enrollment_mail"
    id = db.Column(db.Integer, primary_key=True)
    enrollment_id = db.Column(
        db.Integer, db.ForeignKey("enrollment.id", ondelete="CASCADE"), index=True
    )
    event = db.Column(db.String(16), nullable=False)
    recipient = db.Column(db.String(320), nullable=False)
    status = db.Column(db.String(16), nullable=False, index=True, default="queued")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    claimed_at = db.Column(db.DateTime)
    error = db.Column(db.String(255))
    retried = db.Column(db.Boolean, nullable=False, default=False)
    attempt = db.Column(db.Integer, nullable=False, default=1)
    enrollment = db.relationship("Enrollment")
    __table_args__ = (
        db.UniqueConstraint("enrollment_id", "event", "recipient", "attempt"),
    )

    @property
    def retryable(self):
        return (
            not self.retried
            and self.status in ("failed", "unknown")
            and self.enrollment is not None
            and self.enrollment.state == _EVENTS.get(self.event)
        )


def recipients():
    setting = Settings.query.filter_by(key=_KEY).first()
    return setting.value if setting and setting.value else ""


def _admins():
    return [part.strip() for part in recipients().split(",") if part.strip()]


def set_recipients(text):
    """Normalize unique recipient addresses. The caller commits settings together."""
    addresses = {}
    for part in re.split(r"[,;\n]", text):
        if part.strip():
            address = invitation_email.email_address(part.strip())
            addresses.setdefault(address.lower(), address)
    setting = Settings.query.filter_by(key=_KEY).first() or Settings(key=_KEY)
    setting.value = ", ".join(addresses.values())
    db.session.add(setting)


def configured():
    return bool(recipients()) and portal_auth.portal_available()


def attempts(row):
    return (
        EnrollmentMail.query.filter_by(enrollment_id=row.id)
        .order_by(EnrollmentMail.id.desc())
        .all()
    )


def failed_ids():
    from app.services.enrollment import Enrollment

    return (
        db.select(EnrollmentMail.enrollment_id)
        .join(EnrollmentMail.enrollment)
        .where(
            EnrollmentMail.retried.is_(False),
            EnrollmentMail.status.in_(("failed", "unknown")),
            db.or_(
                *(
                    db.and_(EnrollmentMail.event == event, Enrollment.state == state)
                    for event, state in _EVENTS.items()
                )
            ),
        )
    )


def notify(row, event):
    """Queue private deliveries in the same transaction as the enrollment event."""
    if row.state != _EVENTS[event]:
        return
    targets = _admins() if event in ("requested", "seerr") else [row.email]
    for target in targets or [""]:
        entry = EnrollmentMail(enrollment=row, event=event, recipient=target)
        if not target:
            entry.status = "failed"
            entry.error = "Add an administrator email in Settings, then retry."
        db.session.add(entry)


def _prepare(entry):
    """Only link to authenticated Hub pages, with no embedded setup or invite token."""
    row = entry.enrollment
    if entry.event == "test":
        if entry.recipient not in _admins():
            return False
        return portal_auth.prepare_mail(
            entry.recipient,
            "/admin/inbox",
            "Administrator email test",
            "This address can receive service enrollment notifications. Open the administrator inbox below.",
        )
    if not row or row.state != _EVENTS.get(entry.event):
        return False
    if entry.event in ("requested", "seerr"):
        if entry.recipient not in _admins():
            return False
        if entry.event == "seerr":
            return portal_auth.prepare_mail(
                entry.recipient,
                f"/admin/inbox/{row.id}",
                "Seerr account needs review",
                "A Hub member may already have a Seerr account. Review the match in the admin inbox before linking request history.",
            )
        return portal_auth.prepare_mail(
            entry.recipient,
            f"/admin/inbox/{row.id}",
            "Service access requested",
            f"A member requested access to {row.server_name}. Sign in as an administrator to review request #{row.id}.",
        )
    accounts = portal_auth.approved_accounts(row.email)
    if (
        entry.recipient != row.email
        or row.source not in accounts
        or row.binding != portal_auth.account_binding(accounts)
    ):
        return False
    if entry.event == "declined":
        subject = "Service request declined"
        text = f"Your request for {row.server_name} was declined. Contact your administrator if you have questions."
    else:
        from app.services.enrollment import status

        if status(row) not in ("ready", "setup"):
            return False
        subject = (
            "Service request approved"
            if entry.event == "approved"
            else "Service setup ready"
        )
        text = f"You can now finish setting up {row.server_name}. Sign in to the Hub and continue setup under More services."
    return portal_auth.prepare_mail(
        entry.recipient, "/account#more-services", subject, text
    )


def _send(uid):
    claimed = EnrollmentMail.query.filter_by(id=uid, status="queued").update(
        {"status": "sending", "claimed_at": utcnow()}
    )
    db.session.commit()
    if not claimed:
        return
    try:
        entry = db.session.get(EnrollmentMail, uid)
        if entry is None:
            return
        prepared = _prepare(entry)
        # End the read transaction before waiting for SMTP.
        db.session.commit()
        if prepared is False:
            state, error = (
                "skipped",
                "The request, setup link or recipient is no longer current.",
            )
        elif not prepared:
            state, error = "failed", _CONFIG
        else:
            result = invitation_email._deliver(*prepared)
            state = result.state
            error = {
                "sent": None,
                "failed": "SMTP delivery failed. Check the recipient and Invitation email settings.",
                "unknown": _UNKNOWN,
            }[state]
    except Exception:
        db.session.rollback()
        state, error = "unknown", _UNKNOWN
    EnrollmentMail.query.filter_by(id=uid, status="sending").update(
        {"status": state, "error": error}
    )
    db.session.commit()


def dispatch(app):
    """Do not replay an interrupted submission. The admin can inspect and retry."""
    with app.app_context():
        EnrollmentMail.query.filter(
            EnrollmentMail.status == "sending",
            EnrollmentMail.claimed_at < utcnow() - timedelta(minutes=10),
        ).update({"status": "unknown", "error": _UNKNOWN}, synchronize_session=False)
        db.session.commit()
        ids = db.session.scalars(
            db.select(EnrollmentMail.id)
            .where(EnrollmentMail.status == "queued")
            .order_by(EnrollmentMail.id)
            .limit(10)
        ).all()
        for uid in ids:
            _send(uid)


def _submit(entries):
    db.session.add_all(entries)
    db.session.flush()
    ids = [entry.id for entry in entries]
    db.session.commit()
    for uid in ids:
        _send(uid)
    return entries


def test_recipients():
    targets = _admins()
    if not targets:
        raise ValueError("Save at least one administrator email first.")
    return _submit(
        [EnrollmentMail(event="test", recipient=target) for target in targets]
    )


def retry(entry_id):
    previous = db.session.get(EnrollmentMail, entry_id)
    if not previous or not previous.retryable:
        raise ValueError("Delivery is no longer eligible for retry.")
    targets = [previous.recipient]
    if previous.event in ("requested", "seerr"):
        admins = _admins()
        if previous.recipient not in admins:
            existing = {
                entry.recipient.lower()
                for entry in attempts(previous.enrollment)
                if entry.event == previous.event
            }
            targets = [email for email in admins if email.lower() not in existing]
            if not targets:
                raise ValueError("Save a current administrator email before retrying.")
    won = EnrollmentMail.query.filter_by(id=entry_id, retried=False).update(
        {"retried": True}
    )
    if not won:
        db.session.rollback()
        raise ValueError("Another administrator already retried this email.")
    audit.record(
        "Administration",
        "Enrollment email retried",
        reference=f"Request #{previous.enrollment_id}",
        staged=True,
    )
    try:
        return _submit(
            [
                EnrollmentMail(
                    enrollment_id=previous.enrollment_id,
                    event=previous.event,
                    recipient=address,
                    attempt=previous.attempt + 1,
                )
                for address in targets
            ]
        )
    except IntegrityError:
        db.session.rollback()
        raise ValueError("Another administrator already retried this email.") from None
