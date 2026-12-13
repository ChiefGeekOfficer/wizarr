"""Reviewed member notices and a private, restart-safe SMTP outbox."""

import hashlib
import json
from datetime import timedelta
from email.utils import formatdate, make_msgid

from cryptography.fernet import InvalidToken
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import User
from app.native_models import utcnow
from app.services import audit, portal_auth
from app.services import invitation_email as mail
from app.services.branding import member_message, member_name


class Notice(db.Model):
    __tablename__ = "announcement"
    id = db.Column(db.Integer, primary_key=True)
    request_key = db.Column(db.String(48), nullable=False, unique=True)
    created = db.Column(db.DateTime, nullable=False, index=True)
    subject = db.Column(db.String(150), nullable=False)
    body = db.Column(db.Text, nullable=False)
    audience = db.Column(db.String(255), nullable=False)
    server_id = db.Column(
        db.Integer, db.ForeignKey("media_server.id", ondelete="SET NULL")
    )
    all_servers = db.Column(db.Boolean, nullable=False)
    visible_until = db.Column(db.DateTime, index=True)
    sender = db.Column(db.String(320), nullable=False)
    brand = db.Column(db.String(80), nullable=False)


class Delivery(db.Model):
    __tablename__ = "announcement_delivery"
    id = db.Column(db.Integer, primary_key=True)
    notice_id = db.Column(
        db.Integer,
        db.ForeignKey("announcement.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    address = db.Column(db.String(320), nullable=False)
    account_ids = db.Column(db.JSON, nullable=False)
    state = db.Column(db.String(16), nullable=False, index=True)
    changed = db.Column(db.DateTime, nullable=False)
    __table_args__ = (db.UniqueConstraint("notice_id", "address"),)


def portal_notices(accounts):
    return (
        Notice.query.filter(
            Notice.visible_until > utcnow(),
            db.or_(
                Notice.all_servers.is_(True),
                Notice.server_id.in_([u.server_id for u in accounts]),
            ),
        )
        .order_by(Notice.id.desc())
        .all()
    )


def audience(server_id, ids=None):
    query = User.query.filter(
        User.server_id.isnot(None),
        User.is_disabled.is_(False),
        db.or_(User.expires.is_(None), User.expires > utcnow()),
    )
    if server_id:
        query = query.filter_by(server_id=server_id)
    if ids is not None:
        query = query.filter(User.id.in_(ids))
    addresses = {}
    excluded = []
    # A verified Plex contact is independent of the Plex profile address.
    grant = portal_auth.PortalGrant
    recipients = query.outerjoin(grant, grant.user_id == User.id).with_entities(
        User.id, User.username, User.email, grant.contact_email, grant.shared_binding
    )
    for uid, name, email, contact, shared in recipients.order_by(User.id):
        if contact or shared:
            account = db.session.get(User, uid)
            if account and portal_auth.portal_granted(account):
                email = portal_auth.communication_email(account)
        try:
            address = mail.email_address(email or "")
        except ValueError:
            excluded.append(name)
            continue
        entry = addresses.setdefault(address.lower(), (address, []))
        entry[1].append(uid)
    return addresses, excluded


def smtp():
    config = mail.settings()
    if config.get("enabled") != "true" or not all(
        config.get(k) for k in ("host", "port", "security", "from_email")
    ):
        raise ValueError("Enable invitation email in Settings before sending.")
    try:
        password = (
            mail._cipher().decrypt(config["password"].encode()).decode()
            if config.get("password")
            else ""
        )
    except InvalidToken:
        raise ValueError("Save your SMTP password again in Settings.") from None
    return config, password


def fingerprint(draft, addresses):
    return hashlib.sha256(
        json.dumps([draft, addresses], sort_keys=True).encode()
    ).hexdigest()


def enqueue(draft, addresses, key):
    now = utcnow()
    days = draft["days"]
    notice = Notice(
        request_key=key,
        created=now,
        subject=draft["subject"],
        body=draft["body"],
        audience=draft["audience"],
        server_id=draft["server_id"],
        all_servers=not draft["server_id"],
        visible_until=now + timedelta(days=days) if days else None,
        sender=draft["sender"],
        brand=draft["brand"],
    )
    try:
        db.session.add(notice)
        db.session.flush()
        db.session.add_all(
            Delivery(
                notice_id=notice.id,
                address=address,
                account_ids=ids,
                state="queued",
                changed=now,
            )
            for address, ids in addresses.values()
        )
        audit.record(
            "Announcements",
            "Notice queued",
            reference=f"Notice #{notice.id} · {len(addresses)} emails",
            outcome="Queued",
            staged=True,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        notice = Notice.query.filter_by(request_key=key).first()
        if not notice:
            raise
    return notice.id


def _send(row):
    notice = db.session.get(Notice, row.notice_id)
    if not notice.all_servers and not notice.server_id:
        return "skipped"
    active, _ = audience(notice.server_id, row.account_ids)
    if row.address.lower() not in active:
        return "skipped"
    try:
        config, password = smtp()
    except ValueError:
        return "failed"
    if config["from_email"] != notice.sender or member_name() != notice.brand:
        return "skipped"
    recipient = row.address
    message = member_message(config, recipient, notice.subject)
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain=config["from_email"].rsplit("@", 1)[1])
    message.set_content(notice.body)
    # Never hold a database transaction open during SMTP.
    db.session.commit()
    return mail._deliver(message, recipient, config, password).state


def dispatch(app):
    """Claim each recipient before SMTP. Never replay an uncertain submission."""
    with app.app_context():
        now = utcnow()
        Delivery.query.filter(
            Delivery.state == "sending", Delivery.changed < now - timedelta(minutes=10)
        ).update({"state": "unknown"}, synchronize_session=False)
        Delivery.query.filter(
            Delivery.state == "queued", Delivery.changed < now - timedelta(days=1)
        ).update({"state": "expired"}, synchronize_session=False)
        db.session.commit()
        for _ in range(10):
            next_id = (
                db.session.query(Delivery.id)
                .filter_by(state="queued")
                .order_by(Delivery.id)
                .first()
            )
            if not next_id:
                return
            uid = next_id[0]
            won = Delivery.query.filter_by(id=uid, state="queued").update(
                {"state": "sending", "changed": utcnow()}
            )
            db.session.commit()
            if not won:
                continue
            row = db.session.get(Delivery, uid)
            if not row:
                continue
            notice_id = row.notice_id
            try:
                state = _send(row)
            except Exception:
                db.session.rollback()
                state = "unknown"
                app.logger.warning("Announcement delivery could not be confirmed")
            Delivery.query.filter_by(id=uid, state="sending").update(
                {"state": state, "changed": utcnow()}
            )
            if (
                not Delivery.query.filter_by(notice_id=notice_id)
                .filter(Delivery.state.in_(["queued", "sending"]))
                .first()
            ):
                sent = Delivery.query.filter_by(
                    notice_id=notice_id, state="sent"
                ).count()
                total = Delivery.query.filter_by(notice_id=notice_id).count()
                audit.record(
                    "Announcements",
                    "Delivery finished",
                    reference=f"Notice #{notice_id} · {sent}/{total} accepted",
                    outcome="Success" if sent == total else "Failed",
                    staged=True,
                )
            db.session.commit()
