"""Recent playback devices and sign-in details for the signed-in member."""

from app.extensions import db
from app.models import ActivitySession, User
from app.services import portal_auth as auth


def portal_extras(accounts):
    ids = [user.id for user in accounts]
    # Do not trust usernames, inferred identities or a shared household device.
    activity = ActivitySession
    devices = (
        db.session.query(
            User.username,
            activity.device_name,
            activity.client_name,
            db.func.max(activity.started_at).label("last_seen"),
        )
        .join(User, User.id == activity.wizarr_user_id)
        .filter(
            User.id.in_(ids),
            activity.server_id == User.server_id,
            activity.user_id == User.remote_user_id,
            activity.user_id != "",
            activity.device_name.isnot(None),
            activity.device_name != "",
        )
        .group_by(User.id, User.username, activity.device_name, activity.client_name)
        .order_by(db.desc("last_seen"))
        .limit(8)
        .all()
    )
    addresses = {}
    for user in accounts:
        address = auth.portal_email(user)
        addresses.setdefault(address.lower(), address)
    return {
        "devices": devices,
        "sign_in_addresses": list(addresses.values()),
        "notice_email": auth.communication_email(accounts[0])
        if len(addresses) > 1
        else None,
    }
