from flask import (
    abort,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.blueprints.media_common.routes import (
    _join_template_context,
    create_media_blueprint,
)
from app.extensions import db, limiter
from app.forms.emby_connect import (
    EmbyConnectEmailForm,
    EmbyConnectJoinForm,
    EmbyConnectRetryForm,
    EmbyConnectStartForm,
    EmbyLocalJoinForm,
)
from app.models import Invitation
from app.services.emby_connect import (
    advance,
    check_status,
    emby_server,
    owned_attempt,
    reserve,
    start_pin,
    status_snapshot,
)
from app.services.invites import is_invite_valid

# Create the emby blueprint using the common factory
emby_bp = create_media_blueprint("emby", "/emby")


def _pin_code(attempt):
    if attempt is None:
        return None
    from app.services.emby_connect_pin import display_pin

    return display_pin(attempt)


def _pin_notice():
    return {
        "busy": "A check is already running. Please try Verify with Emby Connect again shortly.",
        "unavailable": "PIN verification could not start. Try again or share your setup reference with the administrator.",
    }.get(request.args.get("pin_notice"))


def _prefill_email(invitation):
    previous = session.get("emby_prefill_email")
    if isinstance(previous, dict) and previous.get("code") == invitation.code:
        return previous.get("email", "")
    return invitation.recipient_email if not invitation.unlimited else ""


@emby_bp.route("/connect/<code>", methods=["GET", "POST"])
@limiter.limit("20 per minute")
def connect_onboarding(code):
    invitation = Invitation.query.filter(
        db.func.lower(Invitation.code) == code.lower()
    ).first()
    if invitation is None or invitation.emby_account_mode not in (
        "connect",
        "optional",
    ):
        abort(404)
    try:
        server = emby_server(invitation)
    except ValueError:
        abort(400)
    attempt = owned_attempt(invitation)
    if not attempt and not is_invite_valid(invitation.code)[0]:
        return render_template("invalid-invite.html"), 404
    if invitation.emby_account_mode == "optional":
        return _optional_onboarding(invitation, server, attempt)
    needs_details = attempt is None or attempt.state in ("new", "password")
    form = EmbyConnectJoinForm() if needs_details else EmbyConnectRetryForm()
    error = _pin_notice()
    if isinstance(form, EmbyConnectJoinForm):
        form.code.data = invitation.code
        if attempt:
            # Retrying password setup may never change the recipient or account.
            form.username.data = attempt.username
            form.email.data = attempt.email
            form.connect_email.data = attempt.connect_email
        elif request.method == "GET":
            form.email.data = _prefill_email(invitation) or ""
            form.connect_email.data = form.email.data
    if request.method == "POST" and form.validate_on_submit():
        if needs_details and attempt is None:
            try:
                attempt = reserve(invitation, form)
            except ValueError as exc:
                error = str(exc)
        if attempt and not error:
            error = advance(
                invitation,
                attempt,
                password=form.password.data
                if isinstance(form, EmbyConnectJoinForm)
                else "",
            )
            if not error:
                # PRG: refresh never repeats a remote mutation.
                return redirect(
                    url_for("emby.connect_onboarding", code=invitation.code)
                )
            if attempt.state not in ("new", "password"):
                needs_details = False
                form = EmbyConnectRetryForm()
    response = make_response(
        render_template(
            "emby-connect.html",
            invitation=invitation,
            server=server,
            attempt=attempt,
            form=form,
            needs_details=needs_details,
            error=error,
            connect_pin=_pin_code(attempt),
        )
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@emby_bp.route("/connect/<code>/status", methods=["POST"])
@limiter.limit("10 per minute")
def connect_status(code):
    invitation = Invitation.query.filter(
        db.func.lower(Invitation.code) == code.lower()
    ).first_or_404()
    if invitation.emby_account_mode not in ("connect", "optional"):
        abort(404)
    try:
        emby_server(invitation)
    except ValueError:
        abort(400)
    attempt = owned_attempt(invitation)
    if attempt is None:
        abort(403)
    result = check_status(invitation, attempt)
    response = jsonify(result)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Retry-After"] = str(result["retry_after"])
    return response


@emby_bp.route("/connect/<code>/resume", methods=["POST"])
@limiter.limit("10 per minute")
def connect_resume(code):
    invitation = Invitation.query.filter(
        db.func.lower(Invitation.code) == code.lower()
    ).first_or_404()
    if invitation.emby_account_mode != "optional":
        abort(404)
    try:
        emby_server(invitation)
    except ValueError:
        abort(400)
    attempt = owned_attempt(invitation)
    if attempt is None:
        abort(403)
    error = advance(invitation, attempt, action="resume")
    result = status_snapshot(attempt, "error" if error else None)
    if error:
        result["message"] = error
    response = jsonify(result)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@emby_bp.route("/connect/<code>/pin", methods=["POST"])
@limiter.limit("3 per minute")
def connect_pin_start(code):
    invitation = Invitation.query.filter(
        db.func.lower(Invitation.code) == code.lower()
    ).first_or_404()
    if invitation.emby_account_mode not in ("connect", "optional"):
        abort(404)
    attempt = owned_attempt(invitation)
    if attempt is None:
        abort(403)
    notice = start_pin(invitation, attempt)
    response = redirect(
        url_for(
            "emby.connect_onboarding",
            code=invitation.code,
            **({"pin_notice": notice} if notice else {}),
        )
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@emby_bp.route("/connect/<code>/continue")
def connect_continue(code):
    invitation = Invitation.query.filter_by(code=code).first_or_404()
    attempt = owned_attempt(invitation)
    if attempt is None or attempt.state not in ("complete", "local_complete"):
        abort(403)
    session["wizard_access"] = invitation.code
    if invitation.wizard_bundle_id:
        session["wizard_bundle_id"] = invitation.wizard_bundle_id
    return redirect(url_for("wizard.start"))


def _optional_onboarding(invitation, server, attempt):
    needs_details = attempt is None or attempt.state in ("new", "password")
    action = request.form.get("action", "")
    if action not in ("", "choose", "link", "skip", "prepare_signup", "finish"):
        abort(400)
    if needs_details:
        if action:
            abort(400)
        form = EmbyLocalJoinForm()
        form.code.data = invitation.code
        if attempt:
            form.username.data = attempt.username
            form.email.data = attempt.email
        elif request.method == "GET":
            form.email.data = _prefill_email(invitation) or ""
    elif attempt.state == "connect_details" and action != "skip":
        # Older open tabs can still submit their original acknowledged form.
        form = EmbyConnectEmailForm() if action == "link" else EmbyConnectStartForm()
        if request.method == "GET":
            form.connect_email.data = attempt.email
    else:
        form = EmbyConnectRetryForm()
    error = _pin_notice()
    if request.method == "POST" and form.validate_on_submit():
        if not attempt:
            try:
                attempt = reserve(invitation, form)
            except ValueError as exc:
                error = str(exc)
        if attempt and not error:
            error = advance(
                invitation,
                attempt,
                password=form.password.data if needs_details else "",
                action=action,
                connect_email=form.connect_email.data
                if isinstance(form, EmbyConnectStartForm)
                else "",
            )
            if not error:
                return redirect(
                    url_for("emby.connect_onboarding", code=invitation.code)
                )
            needs_details = attempt.state in ("new", "password")
            if not needs_details:
                if attempt.state == "connect_details":
                    form = EmbyConnectStartForm()
                    form.connect_email.data = attempt.email
                else:
                    form = EmbyConnectRetryForm()
    if needs_details:
        context = _join_template_context("emby", form, error)
        context.update(
            form_action=url_for("emby.connect_onboarding", code=invitation.code),
            optional_connect=True,
            locked_recipient=attempt is not None,
            show_form=bool(attempt) or bool(error) or bool(form.errors),
        )
        response = make_response(render_template("welcome-jellyfin.html", **context))
    else:
        response = make_response(
            render_template(
                "emby-connect.html",
                invitation=invitation,
                server=server,
                attempt=attempt,
                form=form,
                needs_details=False,
                error=error,
                optional_connect=True,
                connect_pin=_pin_code(attempt),
            )
        )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


# Register purpose-bound existing-account setup routes on the same blueprint.
from app.blueprints.emby import existing_routes  # noqa: E402,F401
