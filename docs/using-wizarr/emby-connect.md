# Emby Connect invitations

This opt-in flow creates a **local Emby user with a local password**, applies the
invitation's normal libraries and permissions, and links that exact user ID to a
separate Emby Connect account. Wizarr never collects a Connect password and does
not create Connect accounts automatically.

## Administrator configuration

For a separate test installation on Unraid, use the
[Compose Manager stack and GitHub image build](../../deploy/unraid/README.md).

In **Create Invitation → Emby account mode**, choose **Local only** or **Emby
Connect**. The mode is saved on the invitation. Existing invitations, including
rows with a NULL mode, remain local-only regardless of later configuration.

Set `EMBY_ACCOUNT_MODE_DEFAULT=connect` in the Wizarr environment to default **new**
Emby invitations to Connect; omit it or use `local` for the existing behavior.
An explicit invitation choice overrides the default. Other server types ignore
this setting. API callers can supply `emby_account_mode` to invitation creation.

Connect currently requires a dedicated invitation to **one Emby server**, without
LDAP creation. Both limited and unlimited invitations are supported. Use separate
invitations for Plex, Jellyfin, or other servers. Mixed/local-only invitations keep
their existing workflow. The create form rejects unsupported Connect combinations
instead of silently provisioning only some servers.

The saved Emby API key must have administrator access to `/Users/{Id}/Connect/Link`.
Keep it only in Wizarr's server configuration. Remote access to Emby must already
work; Connect discovers the server but is not a relay, tunnel, or firewall fix.

## Phone-to-TV journey

1. Open the Wizarr invitation on a phone. Enter a local username, contact email,
   and local password. Retain that local password as Emby recommends: it protects
   direct server access and provides a fallback. TV Connect/PIN sign-in uses the
   separate Connect account, not this local password.
2. Confirm the **Emby Connect email**. Wizarr prefills a previously entered email,
   but the invitee can correct it before starting. It can differ from the contact
   email. An explicit checkbox confirms which separate account will be linked.
3. If necessary, follow **Sign up with Emby**, complete signup and email
   confirmation on Emby's site, then return to the same Wizarr invitation/browser.
4. Submit. Wizarr saves the exact ID returned by `/Users/New` before setting the
   password, applies the normal invitation policy, and calls
   `POST /Users/{Id}/Connect/Link?ConnectUsername=<confirmed-email>` with
   administrator authentication in headers.
5. If Emby returns `IsNewUserInvitation`, finish signup from its email and retry
   linking here. If it returns `IsPending`, accept the account-link confirmation
   email and press **I've confirmed the email — check link**. These can be separate
   emails. Check spam. Signup is never described as automatically completed.
   **Checks are manual:** there is no background polling or countdown. The button
   shows a busy message while contacting Emby and is disabled to prevent duplicate
   submissions. Waiting on the page does not check status or resend an email.
6. Only after verification does Wizarr complete the invitation and show the TV
   instructions. On **each TV**, open Emby, choose Connect/PIN sign-in, visit the
   address displayed by that TV on the phone (usually `https://emby.media/pin`),
   sign in to Connect there, and enter the TV's PIN. Choose the server. Repeat for
   every TV; no server URL entry on the TV is needed.

The final page links to the invitation's normal post-invite server guide.
Pending users must return to the same browser: the session holds a random ownership
nonce. The invitation code or an email address alone cannot take over an in-progress
limited invitation. Lost sessions need administrator help, not a name/email lookup.

## Honest verification and limitations

Reviewed against upstream Wizarr `c683e520a9d8289e73fe8dbf1a57b2ca6f3001ad`
(2026.12.0 development tree), and these Emby primary sources on December 7, 2026:

- [Current Connect overview](https://docs.emby.media/connect.html): create a Connect
  account, link the local user, then use app PIN sign-in.
- [Administrator guide](https://emby.media/support/articles/Emby-Connect.html): keep
  a local password and configure remote access.
- [Link API](https://dev.emby.media/reference/RestAPI/ConnectService/postUsersByIdConnectLink.html):
  administrator-only POST with `ConnectUsername`, `IsPending` and
  `IsNewUserInvitation`. The two booleans must actually be present and boolean.
- [User read-back](https://dev.emby.media/reference/RestAPI/UserService/getUsersById.html):
  `ConnectUserName` and `ConnectLinkType` on the exact local ID.
- [Pending API](https://dev.emby.media/reference/RestAPI/ConnectService/getConnectPending.html):
  the response schema is explicitly unspecified. This implementation accepts only
  an empty JSON list as unambiguous evidence of no outstanding invitations. Any
  nonempty or unfamiliar response remains pending; unrelated pending invitations
  may therefore hold up verification. No undocumented pending-entry IDs are guessed.
- [Emby team's multi-step explanation](https://emby.media/community/topic/70281-trying-to-sign-in-to-emby-connect/):
  historical signup invitations did not finish server linking; a second invitation
  after signup was necessary. This is historical evidence, not a current guarantee.
- [November 2025 API report and staff response](https://emby.media/community/topic/144199-response-code-for-connectlink/):
  an unknown email on 4.9.2.6 returned HTTP 500/NotFound. Therefore an unknown email
  cannot reliably be promised a signup email. A 500 stays a generic retry/signup/
  support state, never an assertion that the email is invalid or that mail was sent.

Verification requires a successful link result, an exact-ID read-back with a stable
Connect account name and `LinkedUser` type, and an empty pending list. A pending
result never completes immediately. Subsequent checks are read-only once a link
exists. A lost link response without an established account-name checkpoint needs
administrator review; Wizarr cannot safely infer which email owns an existing link.
An account linked out of band is never overwritten or silently accepted.

No live Emby requests were made while developing this change. The existing pilot
proves the link endpoint works on that installation, but does **not** validate new
Connect signup, pending confirmation, or its pending-list response. These remain
required staging/pilot checks before production rollout. TV PIN support and app
licensing vary by Emby app/device; a verified link does not prove playback works.

## Retry and support behavior

The `emby_connect_onboarding` table journals ownership, invitation/server IDs,
contact/Connect emails, exact Emby ID, local Wizarr user ID, operation state and a
short-lived lock. It does not store passwords, API tokens, or full API responses.
Treat it and backups as personal data. Emails are fixed after the first submission;
an incorrect confirmed email needs administrator review so a retry cannot replace
an outstanding link. Existing users are never adopted by searching their names or
emails. Libraries, expiry and identity records reuse Wizarr's provisioning helpers.

| State | Behavior |
| --- | --- |
| `new` | Reserved but no remote create started; details can be resubmitted. |
| `creating` | Create may have succeeded but its ID was lost. Never create again. Administrator recovery required. |
| `password` | Exact ID is saved; account is held disabled while password setup retries. Re-enter the local password; no stored password. |
| `configuring` | Reapply normal libraries/permissions to that exact ID; never duplicate the user. |
| `signup` | Emby reported a signup invitation. Finish signup, then retry the link for the same ID/email. |
| `pending` | Read-only verification after confirmation; do not resend mail over an existing link. |
| `email_unavailable`, `link_error` | Signup/confirmation/retry guidance. A retry checks the exact user before any POST. |
| `unverified`, `support` | No completion claim. Changed/existing links, unknown responses and interrupted creation require review. |
| `complete` | Invitation usage and completion committed together; repeated submissions do nothing. |

A database uniqueness constraint reserves a limited invitation once. Unlimited
invitations have separate browser-owned journals. An atomic ten-minute lease blocks
overlapping retries across workers. Use the upstream Gunicorn 120-second request
timeout (or another hard timeout well below ten minutes). Emby calls have bounded
timeouts. After a worker interruption, wait ten minutes and retry. Do not increase
worker timeouts beyond the lease.

The journal lease uses SQL `UPDATE … RETURNING`; SQLite installations need
SQLite 3.35 or newer (also required for native column rollback).

For support reference **EC-N**, inspect journal row `id=N` in an administrator-only
database session. Never expose this table as a public lookup. Verify the exact
saved Emby ID in the Emby dashboard and inspect pending confirmation there. If
`external_user_id` is missing, do not attach a user found by name/email: reconcile
the original creation from trusted server audit evidence, or abandon the invitation
and have the administrator remove/disable the orphan before issuing a fresh one.
Do not clear a journal or flip an invitation to local-only merely to bypass a
failure. Verify passwords, permissions, expiry and any existing link first.

## Migration and update plan (not performed by this coding task)

1. Record the deployed image tag/digest, database revision, volume paths and Emby
   version. Take an application-consistent backup of the **entire Wizarr data
   volume**, including its database, sessions and `secrets.json`. Back up Emby too.
2. Restore a copy into isolated staging. Use a test Emby instance/test API key;
   disable scheduled jobs, notifications and connections to real services there.
3. Build an image from the reviewed branch. Keep the initial default `local`.
   Run `flask db upgrade` through the normal entrypoint. Revision
   `20261207_emby_connect` follows `20261201_admin_session_token`; it adds one nullable
   invitation column and the journal table without rebuilding existing invitations.
4. Confirm existing codes, libraries, server associations and local-only joins
   still work. New and migrated NULL rows stay local-only. Enable Connect on one
   new dedicated staging invitation, with a small library selection.
5. Test an existing Connect account, a completely new email, pending confirmation,
   an invalid email, an unavailable Connect service, and an interrupted request.
   Verify the exact Emby ID, local password, restricted library policy and each TV.
   Check your server's `/Connect/Pending` response before treating pending-flow
   verification as supported. Do not paste API responses/tokens into tickets.
6. Only after an approved rollout, deploy the reviewed image and migrate the
   backed-up production volume. Existing invites keep their mode. Optionally set
   the default to `connect` for future invitations. No live rollout is included here.

## Rollback

- To stop new Connect onboarding, set the default back to `local` and issue only
  local invitations; existing Connect invitations retain their saved mode.
- Before reverting to an older application image, stop public invitation traffic.
  Export/retain the journal securely and revoke **all Connect invitation codes**,
  including pending/unlimited ones. Older code does not understand their mode and
  must never be allowed to redeem them as ordinary local invitations.
- Prefer keeping the additive schema when reverting the image. Alternatively,
  after backup and revocation, `flask db downgrade 20261201_admin_session_token`
  removes only this feature's table/column (SQLite 3.35+ for native DROP COLUMN).
  Test downgrade on the staging copy first. Do not downgrade all upstream migrations.
- A database/image rollback cannot undo remote Emby users, passwords or links.
  Reconcile those by recorded IDs with an administrator. Do not automatically
  unlink/delete users; confirmed users can continue using Emby independently.
- Restoring the old database backup also restores old unused codes. Keep public
  onboarding stopped until those codes are revoked and remote accounts reconciled.

## Related fix: libraries while adding another server

The add-server dialog uses the legacy `/settings/scan-libraries` preview route.
It previously rendered **every** `Library` row after scanning, mixing saved
servers' libraries with the new server. Rendering now uses only the unbound rows
owned by that scan. Existing server rows, enabled flags and invitation associations
are preserved. Regression tests include overlapping external library IDs.

## Review evidence

Local validation on macOS, Python 3.14 and Chromium, with temporary databases and
mock Emby HTTP responses (no live server changes):

| Check | Result |
| --- | --- |
| `pytest --ignore=tests/e2e -o addopts='' -q` | 1,605 passed |
| `pytest tests/e2e -o addopts='' -q` | 15 passed |
| Focused Connect, migration, CSRF, invitation API and library tests | 73 passed |
| `ruff check app` and changed tests; `ruff format --check app` | Passed |
| `djlint app/templates --check --profile=jinja` | Passed |
| `ty check` on the new service, forms and route | Passed |
| `npm --prefix app/static run build` | Passed |

Browser tests use a 390 × 844 viewport and exercise email prefill/correction,
pending confirmation, verified TV instructions, and the unchanged local flow.
Set `EMBY_SCREENSHOTS` to an output directory when running
`tests/e2e/test_emby_connect_e2e.py` to reproduce these captures:

- [Connect form](../../screenshots/emby-connect/emby-connect-mobile.png)
- [Local-only form](../../screenshots/emby-connect/emby-local-only-mobile.png)
- [Pending confirmation](../../screenshots/emby-connect/emby-connect-pending-mobile.png)
- [Verified link and TV instructions](../../screenshots/emby-connect/emby-connect-verified-mobile.png)

Automated API fixtures cover both response flags; they cannot establish how a
particular Emby release sends or confirms real emails. Run the staging journey
above before approving deployment.
