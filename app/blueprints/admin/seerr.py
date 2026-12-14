"""Administration of the optional central Seerr request service."""

from flask import make_response, redirect, render_template, request, url_for
from flask_babel import gettext as _

from app.extensions import db
from app.models import User
from app.services import audit, seerr, seerr_reviews
from app.services import portal_auth as auth
from app.services.enrollment import Enrollment

_MESSAGES = {
    "save": "Seerr settings saved.",
    "link": "Member linked. Their request history and limits remain in Seerr.",
    "remove": "Link removed. The Seerr account was left intact.",
}


def _members():
    seen = set()
    rows = []
    links = {link.person: link for link in seerr.SeerrLink.query.all()}
    users = User.query.join(auth.PortalGrant).order_by(User.username, User.id)
    for user in users:
        if (
            user.id in seen
            or not auth.portal_eligible(user)
            or not auth.portal_granted(user)
        ):
            continue
        accounts = auth.approved_accounts(auth.portal_email(user))
        if user not in accounts:
            continue
        seen.update(a.id for a in accounts)
        problem = None
        link = None
        try:
            link = links.pop(seerr.person(accounts), None)
            if link and link.binding != auth.account_binding(accounts):
                problem = _(
                    "Access changed. Remove the link and review the match again."
                )
        except seerr.SeerrError as exc:
            problem = str(exc)
        rows.append(
            {
                "user": user,
                "email": auth.communication_email(user),
                "problem": problem,
                "link": link,
            }
        )
    return rows, list(links.values())


def _selected():
    uid = request.form.get("account", type=int)
    user = db.session.get(User, uid) if uid else None
    if user:
        accounts = auth.approved_accounts(auth.portal_email(user))
        if user in accounts:
            return accounts
    raise seerr.SeerrError("Choose an approved portal member.")


def _defaults_help(value):
    permissions = seerr.management_permissions(value)
    if permissions:
        reason = _(
            "New Seerr accounts would receive elevated permissions (%(permissions)s). In Seerr → Settings → Users → Default Permissions, turn off those permissions and save.",
            permissions=", ".join(permissions),
        )
    else:
        reason = _(
            "Wizarr connected to Seerr but couldn’t verify the default permissions. Review Settings → Users → Default Permissions in Seerr. Wizarr needs to read these settings before it can create accounts."
        )
    return (
        reason
        + "\n\n"
        + _(
            "Try again here, or uncheck “Let approved members create their Seerr account on first use” and link existing accounts manually."
        )
    )


def settings():
    message = (
        _MESSAGES.get(request.args.get("done")) if request.method == "GET" else None
    )
    error = None
    warning = None
    cfg = seerr.config()
    selected = None
    focus_id = request.args.get("member", type=int)
    review_id = request.args.get("review", type=int)
    query = ""
    matches = []
    if request.method == "POST":
        form = request.form
        action = form.get("action")
        focus_id = form.get("account", type=int)
        try:
            if action == "save":
                seerr.save(
                    form.get("url", ""),
                    form.get("key", "").strip(),
                    active=form.get("enabled") == "yes",
                    auto=form.get("auto") == "yes",
                    public_url=form.get("public_url", ""),
                    passwords=form.get("passwords") == "yes",
                )
            elif action == "check":
                main = seerr.check(cfg)
                message = _(
                    "Connected to Seerr. The API key works and settings are readable."
                )
                if not seerr.safe_permissions(main.get("defaultPermissions")):
                    warning = _defaults_help(main.get("defaultPermissions"))
            elif action == "verify":
                member = seerr.member(_selected())
                message = _(
                    "Seerr verified requests as member #%(id)s.", id=member.user_id
                )
            elif action == "remove":
                link = db.session.get(seerr.SeerrLink, form.get("person", ""))
                if not link or link.fingerprint != form.get("stamp"):
                    raise seerr.SeerrError("This link changed. Refresh and try again.")
                db.session.delete(link)
                audit.record(
                    "Administration",
                    "Seerr member unlinked",
                    reference=f"Seerr #{link.remote_id}",
                    staged=True,
                )
                db.session.commit()
            elif action == "search":
                accounts = _selected()
                selected = db.session.get(User, focus_id)
                query = form.get("query", "").strip()[:254] or auth.communication_email(
                    selected
                )
                matches = seerr.review(accounts, query)
            elif action == "link" and form.get("confirmed") == "yes":
                seerr.link_member(_selected(), form.get("token", ""))
            else:
                raise seerr.SeerrError(
                    "Confirm the accounts belong to the same person."
                )
            if action in _MESSAGES:
                return redirect(
                    url_for("admin.seerr_settings", done=action, member=focus_id), 303
                )
        except seerr.SeerrError as exc:
            error = (
                _defaults_help(exc.value)
                if isinstance(exc, seerr.UnsafeDefaults)
                else str(exc)
            )
            if action == "save":
                if request.headers.get("HX-Target") == "tab-body":
                    # Keep the original inputs mounted. Never echo a submitted API key.
                    response = make_response(error, 400)
                    response.mimetype = "text/plain"
                    response.headers["Cache-Control"] = "private, no-store"
                    response.headers["X-Settings-Error"] = "seerr"
                    return response
                cfg = {
                    **cfg,
                    "url": form.get("url", ""),
                    "public_url": form.get("public_url", ""),
                    **{
                        name: form.get(name) == "yes"
                        for name in ("enabled", "auto", "passwords")
                    },
                }
                if form.get("key"):
                    error += " " + _("Re-enter the API key before saving.")
    members, stale = _members() if cfg.get("secret") else ([], [])
    if request.method == "GET" and review_id:
        row = db.session.get(Enrollment, review_id)
        accounts = seerr_reviews.current(row, cfg.get("url", ""))
        matching = next(
            (
                m
                for m in members
                if m["user"] in accounts and not m["problem"] and not m["link"]
            ),
            None,
        )
        if not matching:
            error = _(
                "This review is closed or the member’s access changed. Return to the inbox to check the request."
            )
        else:
            selected = matching["user"]
            focus_id = selected.id
            query = row.email
            try:
                matches = seerr.review(accounts, query)
            except seerr.SeerrError as exc:
                error = str(exc)
    response = make_response(
        render_template(
            "admin/seerr_settings.html",
            connected=bool(cfg.get("secret")),
            active=cfg.get("enabled"),
            auto=cfg.get("auto"),
            server=cfg.get("url", ""),
            public_url=cfg.get("public_url", ""),
            passwords=cfg.get("passwords"),
            members=members,
            stale=stale,
            selected=selected,
            focus_id=focus_id,
            review_id=review_id,
            query=query,
            matches=matches,
            message=message,
            warning=warning,
            error=error,
        ),
        400 if error else 200,
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Settings-Panel"] = "1"
    return response
