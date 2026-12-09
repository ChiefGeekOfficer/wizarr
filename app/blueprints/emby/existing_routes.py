"""Public, purpose-separated links for an existing Emby account's Connect setup."""

import re

from flask import (
    abort,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)

from app.extensions import limiter
from app.forms.emby_connect import EmbyConnectRetryForm, EmbyConnectStartForm
from app.models import EmbyConnectSetup
from app.services import emby_existing_connect as service
from app.services.emby_connect_pin import display_pin

from .routes import emby_bp


def _private(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _load(code):
    if re.fullmatch(r"[0-9a-f]{64}", code) is None:
        abort(404)
    return EmbyConnectSetup.query.filter_by(code=code).first_or_404()


def _denied():
    return _private(
        make_response(
            render_template(
                "emby-existing-connect.html",
                setup=None,
                server=None,
                form=EmbyConnectRetryForm(),
                error="This setup link is unavailable. Contact your administrator.",
                connect_pin=None,
            ),
            410,
        )
    )


def _owned_post(code):
    setup = _load(code)
    if not service.available(setup):
        abort(410)
    if not service.owned(setup):
        abort(403)
    if not EmbyConnectRetryForm().validate_on_submit():
        abort(400)
    return setup


@emby_bp.route("/setup/<code>", methods=["GET", "POST"])
@limiter.limit("20 per minute")
def existing_connect(code):
    setup = _load(code)
    if not service.available(setup) or (setup.owner_hash and not service.owned(setup)):
        return _denied()
    action = request.form.get("action", "")
    if request.method == "POST" and action not in ("prepare_signup", "finish"):
        abort(400)
    form = (
        EmbyConnectStartForm()
        if setup.state == "connect_details"
        else EmbyConnectRetryForm()
    )
    if request.method == "GET" and isinstance(form, EmbyConnectStartForm):
        form.connect_email.data = setup.email or setup.recipient_email or ""
    error = {
        "busy": "A check is already running. Please try again shortly.",
        "unavailable": "PIN verification could not start. Try again or contact your administrator.",
    }.get(request.args.get("pin_notice"))
    if request.method == "POST" and form.validate_on_submit():
        if not service.claim_owner(setup):
            return _denied()
        error = service.process(
            setup,
            action,
            form.connect_email.data if isinstance(form, EmbyConnectStartForm) else "",
        )
        if not error:
            return _private(redirect(url_for("emby.existing_connect", code=setup.code)))
        if setup.state != "connect_details":
            form = EmbyConnectRetryForm()
    try:
        _user, server = service.safe_target(setup)
    except ValueError:
        return _denied()
    return _private(
        make_response(
            render_template(
                "emby-existing-connect.html",
                setup=setup,
                server=server,
                form=form,
                error=error,
                connect_pin=display_pin(setup),
            )
        )
    )


@emby_bp.route("/setup/<code>/resume", methods=["POST"])
@limiter.limit("10 per minute")
def existing_connect_resume(code):
    setup = _owned_post(code)
    error = service.process(setup, "resume")
    result = service.snapshot(setup, "error" if error else None)
    if error:
        result["message"] = error
    return _private(jsonify(result))


@emby_bp.route("/setup/<code>/status", methods=["POST"])
@limiter.limit("10 per minute")
def existing_connect_status(code):
    setup = _owned_post(code)
    result = service.check_status(setup)
    response = _private(jsonify(result))
    response.headers["Retry-After"] = str(result["retry_after"])
    return response


@emby_bp.route("/setup/<code>/pin", methods=["POST"])
@limiter.limit("3 per minute")
def existing_connect_pin(code):
    setup = _owned_post(code)
    outcome = service.start_pin(setup)
    return _private(
        redirect(
            url_for(
                "emby.existing_connect",
                code=setup.code,
                **(
                    {"pin_notice": outcome}
                    if outcome in ("busy", "unavailable")
                    else {}
                ),
            )
        )
    )
