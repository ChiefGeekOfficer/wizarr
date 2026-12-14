"""Admin enrollment policies, decisions and notification delivery history."""

import hashlib
import json

from flask import abort, make_response, redirect, render_template, request, url_for
from flask_babel import _

from app.extensions import db
from app.models import MediaServer
from app.services import audit, enrollment, enrollment_mail, seerr_reviews


def _revision(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _libraries(server):
    return sorted(
        (lib for lib in server.libraries if lib.enabled), key=lambda lib: lib.id
    )


def _snapshot(server):
    return (
        server.id,
        server.server_type,
        server.name,
        server.url,
        enrollment.policy(server),
        [(lib.id, lib.external_id, lib.name) for lib in _libraries(server)],
    )


def _options(server):
    suffix = f"_{server.id}"
    form = request.form
    return {
        "mode": form.get("mode" + suffix, ""),
        "libraries": [
            int(value) if value.isdecimal() and len(value) <= 18 else -1
            for value in form.getlist("libraries" + suffix)
        ],
        "duration": form.get("duration" + suffix, "").strip(),
        "allow_downloads": form.get("allow_downloads" + suffix) == "yes",
        "allow_live_tv": form.get("allow_live_tv" + suffix) == "yes",
    }


def settings():
    servers = (
        MediaServer.query.filter(MediaServer.server_type.in_(enrollment.PLATFORMS))
        .order_by(MediaServer.name, MediaServer.id)
        .all()
    )
    addresses = enrollment_mail.recipients()
    revision = _revision([addresses, [_snapshot(s) for s in servers]])
    options = {s.id: enrollment.policy(s) for s in servers}
    error = None
    if request.method == "POST":
        try:
            if request.form.get("revision") != revision:
                raise ValueError(
                    _(
                        "Enrollment settings changed. Review the latest values before saving."
                    )
                )
            if request.form.get("action") == "test":
                results = enrollment_mail.test_recipients()
                if not results or any(item.status != "sent" for item in results):
                    raise ValueError(
                        _(
                            "Some test messages failed. Check the admin addresses and email settings."
                        )
                    )
                return redirect(url_for("admin.enrollment_settings", tested=1), 303)
            addresses = request.form.get("recipients", "")
            options = {s.id: _options(s) for s in servers}
            enrollment_mail.set_recipients(addresses)
            for server in servers:
                try:
                    enrollment.save_policy(server, **options[server.id], commit=False)
                except enrollment.EnrollmentError as exc:
                    raise ValueError(f"{server.name} · {exc}") from exc
            audit.record("Administration", "Enrollment settings updated", staged=True)
            db.session.commit()
            return redirect(url_for("admin.enrollment_settings", saved=1), 303)
        except ValueError as exc:
            db.session.rollback()
            error = str(exc)
    response = make_response(
        render_template(
            "admin/enrollment_settings.html",
            servers=servers,
            libraries=_libraries,
            options=options,
            revision=revision,
            addresses=addresses,
            configured=enrollment_mail.configured(),
            error=error,
        ),
        400 if error else 200,
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Settings-Panel"] = "1"
    return response


PENDING = ("pending", "seerr_review")


def pending_count():
    return enrollment.Enrollment.query.filter(
        enrollment.Enrollment.state.in_(PENDING)
    ).count()


def _page(error=None, **context):
    response = make_response(
        render_template(
            "admin/inbox.html",
            error=error,
            configured=enrollment_mail.configured(),
            status=enrollment.status,
            **context,
        ),
        400 if error else 200,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def index():
    view = request.args.get("view", "pending")
    model = enrollment.Enrollment
    query = db.select(model)
    failed = model.id.in_(enrollment_mail.failed_ids())
    if view == "pending":
        query = query.where(model.state.in_(PENDING)).order_by(model.id)
    elif view == "delivery":
        query = query.where(failed).order_by(model.id.desc())
    elif view == "history":
        query = query.where(model.state.notin_(PENDING)).order_by(model.id.desc())
    else:
        abort(404)
    return _page(
        view=view,
        page=db.paginate(query, per_page=25, error_out=False),
        pending=pending_count(),
        delivery=model.query.filter(failed).count(),
    )


def detail(request_id):
    item = db.get_or_404(enrollment.Enrollment, request_id)
    server = item.server
    revision = _revision([item.id, _snapshot(server) if server else None])
    error = None
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action == "retry":
                attempt_id = request.form.get("attempt_id", type=int)
                if not any(
                    a.id == attempt_id and a.retryable
                    for a in enrollment_mail.attempts(item)
                ):
                    abort(400)
                results = enrollment_mail.retry(attempt_id)
                if not results or any(a.status != "sent" for a in results):
                    raise ValueError(
                        _("Email delivery failed. Check the delivery history below.")
                    )
            elif action == "dismiss" and item.state == "seerr_review":
                seerr_reviews.dismiss(item)
            elif action in {"approve", "decline"} and item.state == "pending":
                if action == "approve" and request.form.get("revision") != revision:
                    raise ValueError(
                        _(
                            "The enrollment policy changed. Review the current access before approving."
                        )
                    )
                enrollment.decide(item, approve=action == "approve")
            else:
                abort(400)
            return redirect(url_for("admin.inbox_detail", request_id=request_id), 303)
        except ValueError as exc:
            db.session.rollback()
            error = str(exc)
    policy = enrollment.policy(server) if server else None
    return _page(
        error=error,
        item=item,
        revision=revision,
        attempts=enrollment_mail.attempts(item),
        can_approve=enrollment.can_approve(item),
        policy=policy,
        libraries=[
            lib.name for lib in _libraries(server) if lib.id in policy["libraries"]
        ]
        if server
        else [],
    )
