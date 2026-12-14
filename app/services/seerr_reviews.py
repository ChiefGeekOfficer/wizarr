"""Existing Seerr accounts require explicit administrator confirmation."""

import hashlib

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.native_models import utcnow
from app.services import audit, enrollment_mail
from app.services import portal_auth as auth
from app.services.enrollment import Enrollment


def _key(binding):
    return hashlib.sha256(f"seerr:{binding}".encode()).hexdigest()


def pending(accounts):
    return Enrollment.query.filter_by(
        pending_key=_key(auth.account_binding(accounts)), state="seerr_review"
    ).first()


def enqueue(accounts, address, url):
    """Deduplicate across alternate sign-ins and concurrent activation attempts."""
    binding = auth.account_binding(accounts)
    source = accounts[0]
    row = Enrollment(
        state="seerr_review",
        pending_key=_key(binding),
        binding=binding,
        source=source,
        username=source.username,
        server_name="Seerr",
        email=address,
        policy_digest=hashlib.sha256(url.encode()).hexdigest(),
    )
    try:
        db.session.add(row)
        db.session.flush()
        enrollment_mail.notify(row, "seerr")
        audit.portal("Seerr link review requested", accounts, staged=True)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if not pending(accounts):
            raise


def current(row, url):
    if (
        not row
        or row.state != "seerr_review"
        or not row.source
        or row.policy_digest != hashlib.sha256(url.encode()).hexdigest()
    ):
        return []
    accounts = auth.approved_accounts(auth.portal_email(row.source))
    return (
        accounts
        if row.source in accounts and auth.account_binding(accounts) == row.binding
        else []
    )


def resolve(binding):
    """Commit together with the verified link."""
    Enrollment.query.filter_by(state="seerr_review", binding=binding).update(
        {"state": "seerr_linked", "pending_key": None, "decided_at": utcnow()}
    )


def dismiss(row):
    if not Enrollment.query.filter_by(id=row.id, state="seerr_review").update(
        {"state": "seerr_closed", "pending_key": None, "decided_at": utcnow()}
    ):
        raise ValueError("The review is already closed.")
    audit.record(
        "Administration",
        "Seerr review dismissed",
        reference=f"Request #{row.id}",
        staged=True,
    )
    db.session.commit()
