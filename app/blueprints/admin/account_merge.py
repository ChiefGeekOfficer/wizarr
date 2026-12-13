"""Explicit account review. Matching addresses never authorize a change."""

import hashlib
import json
from collections import defaultdict

from flask import abort, current_app, redirect, render_template, request, url_for
from flask_babel import _
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import User
from app.native_models import NativeMigrationJob
from app.playback_models import PlaybackGroup
from app.services import audit
from app.services import portal_auth as auth
from app.services.identity_linking import (
    EXPLICIT_LINK_SOURCES,
    merge_reviewed,
    primary_account,
)
from app.services.media.client_base import EMAIL_RE


def _address(value):
    value = (value or "").strip()
    return value.lower() if EMAIL_RE.fullmatch(value) else None


def _suggestions():
    # Only load scalar columns, including when the Users page is paginated.
    people = defaultdict(dict)
    for row in db.session.query(
        User.id, User.identity_id, User.email, User.identity_link_source
    ).order_by(User.id):
        if address := _address(row.email):
            # Previous versions created email-only identities. Surface their
            # individual rows so the admin can explicitly confirm or separate.
            key = row.identity_id if row.identity_link_source != "email" else None
            people[address].setdefault(key or -row.id, row.id)
    return [list(group.values()) for group in people.values() if len(group) > 1]


def suggestion_count():
    return len(_suggestions())


def _members(user):
    return list(user.identity.accounts) if user.identity else [user]


def matches_for(user):
    own = _members(user)
    emails = {a for u in own if (a := _address(u.email))}
    if not emails:
        return []
    return (
        User.query.filter(
            User.id.notin_([u.id for u in own]),
            db.func.lower(db.func.trim(User.email)).in_(emails),
        )
        .order_by(User.id)
        .all()
    )


def _ids(values):
    try:
        ids = {int(i) for i in values}
    except ValueError:
        abort(400)
    if any(i <= 0 or i >= 2**63 for i in ids):
        abort(400)
    return ids


def _load(ids):
    rows = (
        User.query.options(db.joinedload(User.server), db.joinedload(User.identity))
        .filter(User.id.in_(ids))
        .order_by(User.id)
        .all()
    )
    if len(rows) != len(ids):
        abort(404)
    return rows


def _review(accounts, detached):
    identities = {u.identity_id for u in accounts if u.identity_id}
    groups = PlaybackGroup.query.filter(PlaybackGroup.identity_id.in_(identities)).all()
    main = primary_account(accounts)
    error = None
    servers = [u.server_id for u in accounts if u.server_id is not None]
    if detached:
        if not detached.identity or len(_members(detached)) != len(accounts):
            abort(400)
        if any(detached.id in g.user_ids for g in groups):
            error = _("Remove this account from playback sync before separating it.")
    elif len(set(servers)) != len(servers):
        error = _(
            "Two accounts use the same server. Keep them separate or detach one before merging."
        )
    elif len(groups) > 1:
        error = _(
            "Both people have playback sync configured. Resolve the duplicate sync before merging."
        )
    elif groups:
        main = primary_account(
            u for u in accounts if u.identity_id == groups[0].identity_id
        )
    elif named := [u for u in accounts if u.identity and u.identity.nickname]:
        main = primary_account(named)
    if NativeMigrationJob.query.filter(
        NativeMigrationJob.identity_id.in_(identities),
        NativeMigrationJob.active_key.isnot(None),
    ).first():
        error = _(
            "Finish or cancel the watch history transfer before changing these accounts."
        )
    return main, error


def _snapshot(accounts, main, detached, eligible, states):
    # Keep credentials and account details out of the signed form value.
    entries = []
    for u in accounts:
        grant = db.session.get(auth.PortalGrant, u.id)
        entries.append(
            (
                u.id,
                u.identity_id,
                u.identity_link_source,
                u.username,
                u.email,
                u.server_id,
                u.server.name if u.server else None,
                auth.user_binding(u) if u.server else None,
                u.identity.nickname if u.identity else None,
                states[u.id],
                u.id in eligible,
                grant.nonce if grant else None,
                grant.shared_binding if grant else None,
            )
        )
    return hashlib.sha256(
        json.dumps([entries, main.id, detached.id if detached else None]).encode()
    ).hexdigest()


def manage_accounts():
    values = request.form if request.method == "POST" else request.args
    ids = _ids(values.getlist("uids"))
    if not ids:
        if request.method == "POST":
            abort(400)
        if request.args.get("conflicts") == "1":
            conflicts = auth.portal_conflicts()
            return render_template(
                "admin/account_merge.html",
                conflicts=conflicts,
                portal_auth=auth,
            )
        suggestions = _suggestions()
        page = max(1, request.args.get("page", 1, type=int))
        batches = suggestions[(page - 1) * 20 : page * 20]
        users = {u.id: u for u in _load({i for batch in batches for i in batch})}
        return render_template(
            "admin/account_merge.html",
            suggestions=[[users[i] for i in batch] for batch in batches],
            page=page,
            more=len(suggestions) > page * 20,
        )
    if request.method == "POST" and db.engine.dialect.name == "sqlite":
        # Acquire SQLite's writer lock before re-reading the signed membership.
        # A second reviewer must see the first commit before comparing snapshots.
        db.session.execute(
            db.update(User).where(db.false()).values(identity_id=User.identity_id)
        )
    selected = _load(ids)
    everyone = {u.id: u for row in selected for u in _members(row)}
    accounts = sorted(everyone.values(), key=lambda u: u.id)
    detached = None
    if "detach" in values:
        detached = everyone.get(values.get("detach", type=int))
        if not detached or len(accounts) < 2:
            abort(400)
    if len(accounts) < 2 or (
        len(ids) == 1 and not detached and not values.get("confirm_group")
    ):
        if request.method == "POST":
            abort(400)
        user = selected[0]
        query = request.args.get("q", "").strip()[:128]
        results = []
        if query:
            results = (
                User.query.filter(
                    User.id.notin_(everyone.keys()),
                    db.or_(
                        User.username.icontains(query, autoescape=True),
                        User.email.icontains(query, autoescape=True),
                    ),
                )
                .order_by(User.username, User.id)
                .limit(51)
                .all()
            )
        return render_template(
            "admin/account_merge.html",
            source=user,
            portal_auth=auth,
            shared=auth.shared_accounts(user),
            accounts=accounts,
            unconfirmed=len(accounts) > 1
            and any(
                u.identity_link_source not in EXPLICIT_LINK_SOURCES for u in accounts
            ),
            matches=matches_for(user),
            query=query,
            results=results[:50],
            limited=len(results) > 50,
            outcome=request.args.get("outcome"),
        )
    main, error = _review(accounts, detached)
    eligible = {u.id for u in accounts if auth.portal_eligible(u)}
    states = {u.id: auth.portal_grant_state(u) for u in accounts}
    existing = bool(main.identity_id) and all(
        u.identity_id == main.identity_id
        and u.identity_link_source in EXPLICIT_LINK_SOURCES
        for u in accounts
    )
    shared = (
        next((group for u in accounts if (group := auth.shared_accounts(u))), [])
        if existing
        else []
    )
    snapshot = _snapshot(accounts, main, detached, eligible, states)
    signer = URLSafeTimedSerializer(current_app.secret_key, salt="account-review-v1")
    status = 200
    if request.method == "POST":
        status = 409
        try:
            current = signer.loads(values.get("review", ""), max_age=900) == snapshot
        except BadData:
            current = False
        if not current:
            error = _(
                "Account details changed or this review expired. Reopen the review and check each account."
            )
        grants = _ids(values.getlist("approve"))
        if (
            not grants <= eligible
            or (detached and grants)
            or values.get("verified") != "yes"
        ):
            abort(400)
        approved = [
            u
            for u in accounts
            if u.id in eligible and (u.id in grants or states[u.id] == "approved")
        ]
        primary = None
        if values.get("share_primary"):
            primary = everyone.get(values.get("share_primary", type=int))
            if detached or not primary or primary.id not in eligible:
                abort(400)
            if not error and (
                primary not in approved
                or len({auth.portal_email(u).lower() for u in approved}) < 2
            ):
                error = _(
                    "Enable portal access for the primary address and at least one other address before sharing sign-in."
                )
        if not error:
            try:
                if detached:
                    remaining = primary_account(u for u in accounts if u != detached)
                    detached.identity.primary_username = remaining.username
                    detached.identity.primary_email = (
                        remaining.email if _address(remaining.email) else None
                    )
                    detached.identity = None
                    detached.identity_link_source = None
                    auth.grant_portal([detached], False)
                else:
                    if not existing:
                        merge_reviewed(accounts, main)
                        db.session.flush()
                    for u in accounts:
                        if u in approved:
                            auth.grant_portal([u], True)
                        elif states[u.id] == "stale" and auth.portal_granted(u):
                            # Returning to a previous identity cannot revive an old approval.
                            auth.grant_portal([u], False)
                    db.session.flush()
                    if any(auth.approval_blockers(u) for u in approved):
                        error = _(
                            "Another approved person uses this email. Resolve that conflict before enabling portal access."
                        )
                    elif primary:
                        auth.share_sign_in(approved, primary)
                        audit.record(
                            "Administration",
                            "Shared sign-in approved",
                            approved,
                            staged=True,
                        )
                if error:
                    db.session.rollback()
                else:
                    audit.record(
                        "Administration",
                        "Accounts separated"
                        if detached
                        else "Portal access reviewed"
                        if existing
                        else "Accounts merged",
                        accounts,
                        staged=True,
                    )
                    db.session.commit()
                    return redirect(
                        url_for(
                            "admin.merge_accounts",
                            uids=(detached or main).id,
                            outcome="separated"
                            if detached
                            else "reviewed"
                            if existing
                            else "merged",
                        ),
                        303,
                    )
            except IntegrityError:
                db.session.rollback()
                error = _(
                    "Could not save the change. Refresh and review the accounts again."
                )
    return render_template(
        "admin/account_merge.html",
        accounts=accounts,
        main=main,
        existing=existing,
        primary=shared[0] if shared and len(shared) == len(eligible) else None,
        portal_auth=auth,
        detached=detached,
        states=states,
        eligible=eligible,
        review=signer.dumps(snapshot),
        error=error,
        different=len(
            {_address(auth.portal_email(u)) for u in accounts if u.id in eligible}
        )
        > 1,
    ), status
