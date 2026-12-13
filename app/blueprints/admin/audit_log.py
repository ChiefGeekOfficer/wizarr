"""Admin-only history and per-person timeline."""

from datetime import UTC, datetime, timedelta

from flask import abort, make_response, redirect, render_template, request, url_for
from sqlalchemy import func, or_

from app.extensions import db
from app.models import Settings, User
from app.services import audit
from app.services.audit import Event


def person_events(user):
    accounts = user.identity.accounts if user.identity else [user]
    return Event.query.filter(
        Event.users.any(User.id.in_([u.id for u in accounts]))
    ).order_by(Event.id.desc())


def activity_log():
    if request.method == "POST":
        days = request.form.get("days", type=int)
        if days not in audit.PERIODS:
            abort(400)
        setting = Settings.query.filter_by(key=audit.RETENTION_KEY).first() or Settings(
            key=audit.RETENTION_KEY
        )
        setting.value = str(days)
        db.session.add(setting)
        audit.record(
            "Administration", "Retention updated", reference=f"{days} days", staged=True
        )
        db.session.commit()
        return redirect(url_for("admin.activity_log"), 303)

    uid = request.args.get("user", type=int)
    person = db.get_or_404(User, uid) if uid else None
    query = person_events(person) if person else Event.query.order_by(Event.id.desc())
    q = request.args.get("q", "").strip()[:100]
    category = request.args.get("category", "")
    outcome = request.args.get("outcome", "")
    filters = {"user": uid, "q": q, "category": category, "outcome": outcome}
    if category in audit.CATEGORIES:
        query = query.filter_by(category=category)
    if outcome in audit.OUTCOMES:
        query = query.filter_by(outcome=outcome)
    if q:
        query = query.filter(
            or_(
                *(
                    column.icontains(q, autoescape=True)
                    for column in (
                        Event.actor,
                        Event.subject,
                        Event.action,
                        Event.reason,
                        Event.ip,
                        Event.browser,
                    )
                )
            )
        )
    page = query.paginate(
        page=min(1000000, max(1, request.args.get("page", 1, type=int))),
        per_page=30,
        error_out=False,
    )
    recent = datetime.now(UTC) - timedelta(minutes=15)
    alerts = (
        db.session.query(Event.ip, func.count(Event.id))
        .filter(
            Event.category == "Portal",
            Event.outcome.in_(["Failed", "Blocked"]),
            Event.ip.isnot(None),
            Event.reason != "Mail delivery unconfirmed",
            Event.occurred >= recent,
            Event.action.in_(
                [
                    "Sign-in requested",
                    "Code sign-in",
                    "Magic link sign-in",
                    "Portal access",
                ]
            ),
        )
        .group_by(Event.ip)
        .having(func.count(Event.id) >= 5)
        .order_by(func.count(Event.id).desc())
        .limit(5)
        .all()
    )
    response = make_response(
        render_template(
            "admin/activity.html",
            page=page,
            filters=filters,
            person=person,
            alerts=alerts if not person else [],
            categories=audit.CATEGORIES,
            outcomes=audit.OUTCOMES,
            periods=audit.PERIODS,
            days=audit.retention(),
        )
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response
