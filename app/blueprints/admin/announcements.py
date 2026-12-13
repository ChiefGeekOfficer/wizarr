"""Compose, review and track member announcements."""

from flask import abort, make_response, redirect, render_template, request, url_for

from app.extensions import db, scheduler_disabled_by_env
from app.models import MediaServer
from app.native_models import utcnow
from app.services import announcements as notices
from app.services import audit
from app.services import invitation_email as mail
from app.services.announcements import Delivery, Notice
from app.services.branding import member_name


def _page(**context):
    response = make_response(
        render_template("admin/announcements.html", now=utcnow(), **context)
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _redirect(uid):
    return redirect(url_for("admin.announcement_detail", notice_id=uid), 303)


def compose():
    servers = MediaServer.query.order_by(MediaServer.name).all()
    action = request.form.get("action")
    error = None
    form = request.form
    subject = form.get("subject", "").strip()
    body = form.get("body", "").replace("\r\n", "\n").strip()
    if request.method == "GET" and request.args.get("template") == "maintenance":
        subject = "Scheduled maintenance"
        body = "Hi everyone,\n\nWe’ll be performing maintenance on [date] from [start time] to [end time] [time zone].\n\nDuring this window, [affected services] may be unavailable. If playback stops, please try again after maintenance ends.\n\nThanks for your patience!"
    days = form.get("days", 0, type=int)
    target = form.get("server", "all")
    server = next((s for s in servers if str(s.id) == target), None)
    if target != "all" and not server:
        abort(400)
    if days not in (0, 1, 3, 7):
        abort(400)
    server_id = server.id if server else None
    addresses, excluded = {}, []
    if action in ("review", "send"):
        addresses, excluded = notices.audience(server_id)
    draft = {
        "subject": subject,
        "body": body,
        "days": days,
        "server_id": server_id,
        "audience": server.name if server else "All servers",
        "brand": member_name(),
    }
    token = None
    unavailable = None
    try:
        config, _ = notices.smtp()
        draft["sender"] = config["from_email"]
        if scheduler_disabled_by_env():
            raise ValueError(
                "The background scheduler is disabled. Enable it to send announcements."
            )
    except ValueError as exc:
        unavailable = str(exc)
    if request.method == "POST" and action != "edit":
        if action not in ("review", "send"):
            abort(400)
        if unavailable:
            error = unavailable
        elif not subject or len(subject) > 150 or not subject.isprintable():
            error = "Enter a single-line subject of up to 150 characters."
        elif not body or len(body) > 10000 or "\x00" in body or "\r" in body:
            error = "Enter a message of up to 10,000 characters."
        elif any(
            field in body
            for field in (
                "[date]",
                "[start time]",
                "[end time]",
                "[time zone]",
                "[affected services]",
            )
        ):
            error = "Replace the bracketed maintenance details before reviewing."
        elif not addresses:
            error = "No active accounts in this audience have a valid email address."
        else:
            digest = notices.fingerprint(draft, addresses)
            if action == "send":
                try:
                    key = mail.token_key(form.get("proof"), "announcement", digest)
                except ValueError:
                    error = "The audience or message changed, or this review expired. Review it again before sending."
                else:
                    return _redirect(notices.enqueue(draft, addresses, key))
            else:
                token = mail.token("announcement", digest)
    history = Notice.query.order_by(Notice.id.desc()).paginate(
        per_page=10, error_out=False
    )
    return _page(
        draft=draft,
        servers=servers,
        addresses=addresses,
        excluded=excluded,
        proof=token,
        history=history,
        error=error,
        unavailable=unavailable,
    )


def detail(notice_id):
    notice = db.get_or_404(Notice, notice_id)
    rows = Delivery.query.filter_by(notice_id=notice_id)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "cancel":
            rows.filter_by(state="queued").update(
                {"state": "cancelled", "changed": utcnow()}
            )
            label = "Pending emails cancelled"
        elif action == "hide":
            notice.visible_until = None
            label = "Portal notice removed"
        else:
            abort(400)
        audit.record(
            "Announcements", label, reference=f"Notice #{notice_id}", staged=True
        )
        db.session.commit()
        return _redirect(notice_id)
    counts = dict(
        rows.with_entities(Delivery.state, db.func.count(Delivery.id))
        .group_by(Delivery.state)
        .all()
    )
    return _page(
        notice=notice,
        counts=counts,
        rows=rows.order_by(Delivery.address).paginate(per_page=50, error_out=False),
        pending=counts.get("queued", 0) + counts.get("sending", 0),
    )
