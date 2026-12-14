"""Member discovery uses the portal session and a server-selected Seerr identity."""

from functools import wraps

from flask import abort, flash, redirect, render_template, request, session, url_for
from flask_babel import gettext as _

from app.blueprints.portal import portal_accounts, portal_bp
from app.extensions import db, limiter
from app.services import audit, seerr, title_links
from app.services import discover as catalog


def _member(view):
    @wraps(view)
    def run(**kwargs):
        accounts = portal_accounts()
        if not seerr.enabled():
            abort(404)
        try:
            client = seerr.member(
                accounts, provision=request.endpoint == "portal.discover_activate"
            )
            return view(accounts, client, **kwargs)
        except seerr.SeerrError as exc:
            if request.method == "GET" and request.args.get("label") == "1":
                return "", 204
            if isinstance(exc, seerr.ReviewPending):
                return render_template(
                    "portal/discover.html",
                    accounts=accounts,
                    error=str(exc),
                    review_pending=True,
                ), 200
            unlinked = isinstance(exc, seerr.Unlinked)
            if request.method == "POST":
                audit.portal("Media requests", accounts, outcome="Failed")
            activate = unlinked and seerr.auto_provision()
            return render_template(
                "portal/discover.html",
                accounts=accounts,
                error=str(exc),
                activate=activate,
            ), 200 if activate else (
                409
                if unlinked or request.endpoint == "portal.discover_activate"
                else 502
            )

    return run


@portal_bp.post("/discover/activate")
@limiter.limit("3 per minute")
@_member
def discover_activate(accounts, _client):
    audit.portal("Media requests activated", accounts)
    if request.form.get("destination") == "sign-in":
        return redirect(url_for("portal.seerr_sign_in"), code=303)
    return redirect(url_for("portal.discover"), code=303)


def _page():
    page = request.args.get("page", 1, type=int)
    if not 1 <= page <= 500:
        abort(400)
    return page


@portal_bp.get("/discover")
@limiter.limit("60 per minute")
@_member
def discover(accounts, client):
    page = _page()
    feed = request.args.get("feed", "trending")
    query = request.args.get("q", "").strip()
    if feed not in ("trending", "movies", "tv") or len(query) > 120:
        abort(400)
    items, pages = catalog.browse(client, feed, query, page)
    return render_template(
        "portal/discover.html",
        accounts=accounts,
        items=items,
        feed=feed,
        query=query,
        page=page,
        pages=min(500, pages),
    )


@portal_bp.get("/discover/requests")
@limiter.limit("30 per minute")
@_member
def discover_requests(accounts, client):
    page = _page()
    entries, pages = catalog.history(client, page)
    return render_template(
        "portal/discover.html",
        accounts=accounts,
        entries=entries,
        limits=catalog.quotas(client),
        page=page,
        pages=min(500, pages),
    )


@portal_bp.route("/discover/<kind>/<int:tmdb>", methods=["GET", "POST"])
@limiter.limit("90 per minute")
@limiter.limit("10 per minute", methods=["POST"])
@_member
def discover_detail(accounts, client, kind, tmdb):
    if kind not in ("movie", "tv") or not 0 < tmdb <= 2147483647:
        abort(404)
    item = catalog.detail(client, kind, tmdb)
    if request.method == "GET" and request.args.get("label") == "1":
        # Request rows only include TMDB IDs. Load visible titles progressively.
        return render_template("portal/discover_label.html", item=item)
    options = []
    link = None
    if item["playable"]:
        link = db.session.get(seerr.SeerrLink, seerr.person(accounts))
        options = title_links.choices(
            accounts, link.playback_platform if link else None
        )
    if request.method == "POST" and "play" in request.form:
        selected = request.form.get("play", type=int)
        choice = next((o for o in options if o["account"].id == selected), None)
        if not choice or not link or link.remote_id != client.user_id:
            abort(403)
        destination = title_links.resolve(choice, item)
        if destination:
            link.playback_platform = choice["platform"]
            db.session.commit()
            return redirect(destination, code=303)
        return render_template(
            "portal/discover.html",
            accounts=accounts,
            item=item,
            fallback=choice,
            options=options,
        )
    limits = catalog.quotas(client) if item["requestable"] else {}
    if request.method == "POST":
        try:
            catalog.submit(client, item, limits, request.form.getlist("seasons"))
        except seerr.SeerrError as exc:
            audit.portal("Media request", accounts, outcome="Failed")
            flash(str(exc), "portal-error")
            return redirect(
                url_for("portal.discover_detail", kind=kind, tmdb=tmdb), code=303
            )
        audit.portal("Media request", accounts)
        flash(
            _("Request submitted for %(title)s.", title=item["title"]), "portal-success"
        )
        return redirect(url_for("portal.discover_requests"), code=303)
    return render_template(
        "portal/discover.html",
        accounts=accounts,
        item=item,
        limits=limits,
        options=options,
    )


@portal_bp.get("/seerr")
@limiter.limit("20 per minute")
@_member
def seerr_sign_in(accounts, client):
    return render_template(
        "portal/seerr_sign_in.html",
        accounts=accounts,
        options=seerr.sign_in_options(accounts, client),
        fresh=not session["portal"].get("restored"),
    )


@portal_bp.post("/seerr/password")
@limiter.limit("5 per 15 minutes")
def seerr_password():
    accounts = portal_accounts(fresh=True)
    if not seerr.enabled():
        abort(404)
    password = request.form.get("password", "")
    try:
        if password != request.form.get("confirm_password"):
            raise seerr.SeerrError(_("The passwords do not match."))
        seerr.reset_password(accounts, request.form.get("stamp", ""), password)
    except seerr.SeerrError as exc:
        audit.portal("Seerr password change", accounts, outcome="Failed")
        flash(str(exc), "portal-error")
    else:
        audit.portal("Seerr password change", accounts)
        flash(
            _(
                "Seerr password saved. Use your Seerr email and new password to sign in."
            ),
            "portal-success",
        )
    return redirect(url_for("portal.seerr_sign_in"), code=303)
