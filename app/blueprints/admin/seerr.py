"""Administration of the optional central Seerr request service."""

from flask import make_response, redirect, render_template, request, url_for
from flask_babel import gettext as _

from app.extensions import db
from app.models import User
from app.services import audit, seerr
from app.services import portal_auth as auth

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


def settings():
    message = (
        _MESSAGES.get(request.args.get("done")) if request.method == "GET" else None
    )
    error = None
    cfg = seerr.config()
    selected = None
    query = ""
    matches = []
    if request.method == "POST":
        form = request.form
        action = form.get("action")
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
                    message = _(
                        "Connected. Check Seerr’s default permissions before enabling new accounts."
                    )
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
                selected = accounts[0]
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
                return redirect(url_for("admin.seerr_settings", done=action), 303)
        except seerr.SeerrError as exc:
            error = str(exc)
    members, stale = _members() if cfg.get("secret") else ([], [])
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
            query=query,
            matches=matches,
            message=message,
            error=error,
        ),
        400 if error else 200,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response
