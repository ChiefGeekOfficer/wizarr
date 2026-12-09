"""Administrator progress labels derived only from saved onboarding evidence."""

from datetime import UTC, datetime, timedelta

# These descriptions intentionally do not claim to observe central signup/email.
_STATES = {
    "verify_ready": (
        "Ready to verify Connect access",
        "The account is already linked. The recipient can use this verification link to sign in with Emby Connect; no new account or link is created.",
        "waiting",
    ),
    "new": (
        "Local setup not started",
        "The invitee can return to their invitation to create their local account.",
        "waiting",
    ),
    "creating": (
        "Creating local account",
        "If this step remains unfinished, review setup diagnostics before retrying account creation.",
        "waiting",
    ),
    "password": (
        "Local setup unfinished",
        "The invitee must return to finish their local password setup.",
        "attention",
    ),
    "configuring": (
        "Applying account settings",
        "Library permissions and local account settings have not finished saving.",
        "waiting",
    ),
    "local_ready": (
        "Choosing sign-in option",
        "The local account is ready. The invitee can choose Connect or continue with local sign-in.",
        "waiting",
    ),
    "connect_details": (
        "Choosing Connect account",
        "The invitee must confirm which email belongs to their separate Emby Connect account.",
        "waiting",
    ),
    "connect_waiting": (
        "Waiting for Connect signup",
        "The invitee saved their Connect email for the signup step. Wizarr cannot see whether central signup or email confirmation is finished; they can return to this invitation to continue.",
        "waiting",
    ),
    "linking": (
        "Link request unfinished",
        "A link request was started. Review diagnostics before retrying; do not create another user.",
        "attention",
    ),
    "signup": (
        "Signup / email step",
        "Emby requested a new Connect account invitation. Wizarr cannot see whether central signup or email confirmation is finished; the invitee must return to continue.",
        "waiting",
    ),
    "pending": (
        "Awaiting Connect verification",
        "Emby reported a pending link. The invitee can finish email confirmation and return to verify their account.",
        "waiting",
    ),
    "unverified": (
        "Awaiting Connect verification",
        "The saved link is not yet verified. The invitee can return to complete account verification.",
        "waiting",
    ),
    "link_error": (
        "Connect link needs retry",
        "The link request could not be confirmed. The invitee can return to retry; diagnostics contain the last recorded failure.",
        "attention",
    ),
    "email_unavailable": (
        "Check Connect email",
        "Emby did not accept the Connect email. Ask the invitee to check their account details and contact you for help.",
        "attention",
    ),
    "support": (
        "Administrator review",
        "Review setup diagnostics using this setup reference before changing or retrying the account.",
        "attention",
    ),
    "complete": (
        "Connect verified",
        "This invitation's Connect setup completed and the exact local account link was verified.",
        "complete",
    ),
    "local_complete": (
        "Local only",
        "The invitee continued with local sign-in. Connect verification was not required to finish this invitation.",
        "local",
    ),
}


def attempt_status(attempt, now=None):
    now = now or datetime.now(UTC).replace(tzinfo=None)
    label, detail, tone = _STATES.get(attempt.state, _STATES["support"])
    lease = attempt.locked_at
    if lease and lease.tzinfo:
        lease = lease.astimezone(UTC).replace(tzinfo=None)
    running = bool(lease and timedelta(0) <= now - lease < timedelta(minutes=10))
    failure_stages = {
        "new": {None, "preflight"},
        "password": {"preflight", "secure_user", "set_password"},
        "configuring": {"configure_user", "enable_user", "save_user"},
    }
    if (
        not running
        and attempt.diagnostic_code
        and attempt.diagnostic_stage in failure_stages.get(attempt.state, set())
    ):
        label, detail, tone = (
            "Local setup needs retry",
            "The last saved local setup attempt failed. Review Setup diagnostics before asking the invitee to return and retry.",
            "attention",
        )
    if attempt.state == "local_ready" and attempt.connect_email:
        if running:
            label, detail, tone = (
                "Finishing Connect setup",
                "A saved Connect setup request is running. Wait for it to finish before retrying.",
                "waiting",
            )
        else:
            label, detail, tone = (
                "Connect setup needs retry",
                "The local account and Connect email are saved, but linking has not finished. The invitee can return to continue setup.",
                "attention",
            )
    if (
        attempt.state in {"pending", "unverified", "link_error"}
        and attempt.connect_pin_secret
    ):
        created = attempt.connect_pin_created_at
        if created and created.tzinfo:
            created = created.astimezone(UTC).replace(tzinfo=None)
        if created and timedelta(0) <= now - created < timedelta(minutes=10):
            label, detail, tone = (
                "Waiting for PIN verification",
                "The invitee has a verification PIN. They must sign in at Emby Connect and approve it; Wizarr has not verified the account yet.",
                "waiting",
            )
        else:
            label, detail, tone = (
                "Verification PIN expired",
                "The saved PIN is expired or unavailable. The invitee can return to request a new verification PIN.",
                "attention",
            )
    return {
        "reference": f"EC-{attempt.id}",
        "username": attempt.username,
        "label": label,
        "detail": detail,
        "tone": tone,
        "last_checked_at": attempt.last_checked_at,
        "verified_at": attempt.connect_verified_at,
    }


def invitation_status(invitation, attempts):
    servers = list(invitation.servers) or (
        [invitation.server] if invitation.server else []
    )
    if not any(server.server_type == "emby" for server in servers):
        return None
    if not attempts and invitation.emby_account_mode not in {"connect", "optional"}:
        return None
    rows = [attempt_status(attempt) for attempt in attempts]
    counts = {
        "verified": sum(row["tone"] == "complete" for row in rows),
        "local": sum(row["tone"] == "local" for row in rows),
        "unfinished": sum(row["tone"] not in {"complete", "local"} for row in rows),
    }
    if not rows:
        label, tone = "Connect setup not started", "waiting"
    elif len(rows) == 1:
        label, tone = rows[0]["label"], rows[0]["tone"]
    else:
        label = f"{counts['verified']} verified · {counts['local']} local only · {counts['unfinished']} unfinished"
        tone = (
            "attention"
            if any(row["tone"] == "attention" for row in rows)
            else "waiting"
            if counts["unfinished"]
            else "complete"
        )
    return {"label": label, "tone": tone, "rows": rows, "counts": counts}
