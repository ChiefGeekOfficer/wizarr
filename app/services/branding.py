"""Shared display name for public pages and outgoing member email."""

from email.message import EmailMessage
from email.utils import formataddr

from sqlalchemy.exc import OperationalError, PendingRollbackError

from app.extensions import db
from app.models import Settings
from app.settings_cache import get_cached_setting


def _load_member_name() -> str:
    with db.session.no_autoflush:
        rows = Settings.query.filter(Settings.key.in_(("member_name", "server_name")))
        values = {row.key: row.value for row in rows}
    for key in ("member_name", "server_name"):
        # Legacy display names were not validated for use as mail headers.
        name = (values.get(key) or "").strip()
        if name and name != "None" and name.isprintable():
            return name[:80]
    return "Wizarr"


def member_name() -> str:
    try:
        return get_cached_setting("member_name", _load_member_name) or "Wizarr"
    except (OperationalError, PendingRollbackError) as exc:
        if "database is locked" not in str(exc).lower():
            raise
        return "Wizarr"


def inject_member_name() -> dict[str, str]:
    return {"member_name": member_name()}


def member_message(config: dict, recipient: str, subject: str) -> EmailMessage:
    """Honor the configured SMTP sender and identify the member site in the subject."""
    name = member_name()
    message = EmailMessage()
    message["From"] = formataddr(
        (config.get("from_name") or name, config["from_email"])
    )
    message["To"] = recipient
    message["Subject"] = f"{name} — {subject}" if name != "Wizarr" else subject
    return message
