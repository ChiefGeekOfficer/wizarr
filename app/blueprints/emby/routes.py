from flask import (
    abort,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.blueprints.media_common.routes import create_media_blueprint
from app.extensions import db, limiter
from app.forms.emby_connect import EmbyConnectJoinForm, EmbyConnectRetryForm
from app.models import Invitation
from app.services.emby_connect import advance, emby_server, owned_attempt, reserve
from app.services.invites import is_invite_valid

# Create the emby blueprint using the common factory
emby_bp = create_media_blueprint("emby", "/emby")


@emby_bp.route("/connect/<code>", methods=["GET", "POST"])
@limiter.limit("20 per minute")
def connect_onboarding(code):
    invitation = Invitation.query.filter(
        db.func.lower(Invitation.code) == code.lower()
    ).first()
    if invitation is None or invitation.emby_account_mode != "connect":
        abort(404)
    try:
        server = emby_server(invitation)
    except ValueError:
        abort(400)
    attempt = owned_attempt(invitation)
    if not attempt and not is_invite_valid(invitation.code)[0]:
        return render_template("invalid-invite.html"), 404
    needs_details = attempt is None or attempt.state in ("new", "password")
    form = EmbyConnectJoinForm() if needs_details else EmbyConnectRetryForm()
    error = None
    if isinstance(form, EmbyConnectJoinForm):
        form.code.data = invitation.code
        if attempt:
            # Retrying password setup may never change the recipient or account.
            form.username.data = attempt.username
            form.email.data = attempt.email
            form.connect_email.data = attempt.connect_email
        elif request.method == "GET":
            form.email.data = session.get("emby_prefill_email", "")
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
        )
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@emby_bp.route("/connect/<code>/continue")
def connect_continue(code):
    invitation = Invitation.query.filter_by(code=code).first_or_404()
    attempt = owned_attempt(invitation)
    if attempt is None or attempt.state != "complete":
        abort(403)
    session["wizard_access"] = invitation.code
    if invitation.wizard_bundle_id:
        session["wizard_bundle_id"] = invitation.wizard_bundle_id
    return redirect(url_for("wizard.start"))
