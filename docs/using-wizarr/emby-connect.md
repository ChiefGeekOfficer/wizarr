# Emby Connect invitations

This opt-in flow creates a **local Emby user with a local password**, applies the
invitation's normal libraries and permissions, and links that exact user ID to a
separate Emby Connect account. Wizarr never collects a Connect password and does
not create Connect accounts automatically.

## Administrator configuration

For a separate test installation on Unraid, use the
[Compose Manager stack and GitHub image build](../../deploy/unraid/README.md).

In **Create Invitation → Emby account mode**, choose:

- **Let the invitee choose** (`optional`, the default for new dedicated Emby
  invitations): create the local account, then offer Connect with an explainer.
- **Local only** (`local`): retain the original local-only onboarding.
- **Emby Connect** (`connect`): require the existing Connect onboarding path.

The mode is saved on each invitation. Existing invitations retain their saved
mode; old rows with a NULL mode remain local-only. Changing a default never
rewrites invitations or existing users.

Set `EMBY_ACCOUNT_MODE_DEFAULT=optional`, `local`, or `connect` in the Wizarr
environment. The application and example Unraid stack now default to `optional`.
An existing stack explicitly configured with `local` keeps that default until
its operator changes the environment value. API callers can supply the saved
`emby_account_mode` explicitly. Other server types ignore this setting.

Optional and required Connect modes need a dedicated invitation to **one Emby
server**, without LDAP creation. Both limited and unlimited invitations work.
For mixed-server/LDAP invitations, select Local only. API requests that omit the
mode fall back to Local only for these combinations when the default is optional;
explicit unsupported combinations are rejected rather than partially provisioned.

The saved Emby API key must have administrator access to `/Users/{Id}/Connect/Link`.
Keep it only in Wizarr's server configuration. Remote access to Emby must already
work; Connect discovers the server but is not a relay, tunnel, or firewall fix.

## Recipient notes and email delivery

You can label a single-use invitation, add a private admin note, and optionally
[email its link](invitation-email.md). The recipient email prefills onboarding but
remains editable and requires separate confirmation before Connect linking.

## Phone-to-TV journey

### Let the invitee choose

1. Open the invitation on a phone. The original animated **Accept Invitation**
   screen, shimmer background, expanding card and account form are preserved.
2. Create the local account with a username, contact email and local password.
   Wizarr journals the exact ID returned by `/Users/New`, sets the password and
   applies the invitation's library permissions before offering Connect. No
   Connect API call happens at this step. The password protects direct server
   access and provides a fallback, as Emby recommends.
3. Read the short **Make TV sign-in easier** explainer: use a phone and TV PIN
   instead of typing the server address. Choose **Yes, set up Emby Connect** or
   **Skip Connect — use local sign-in**.
4. Follow three numbered steps: **Create your free Connect account**, **Confirm
   your email**, then **Return here and link your account**. The prominent
   signup button opens [Emby's registration page](https://emby.media/community/register/)
   in a new tab; keep the invitation open. Existing account holders can use the
   sign-in link and continue. Enter the Connect email (prefilled but editable),
   check that the separate account exists and its email is confirmed, then press
   **Link my Emby Connect account**. Wizarr never asks for the Connect password.
   The checkbox is the invitee's acknowledgment; actual linking is still verified
   through Emby. Opening signup never submits the invitation or starts linking.
5. Link the saved local ID. New-account invitations and pending confirmations
   remain incomplete until verified. Checks are manual; buttons show a busy
   message while contacting Emby. Waiting does not poll or resend email.
6. After verification, follow the **each TV** instructions: open Emby, choose
   Connect/PIN, open the address shown by that TV on the phone (usually
   `https://emby.media/pin`), sign in to Connect there, and enter the TV's PIN.
   Choose the server. Repeat on every TV; no server URL entry is needed.

Skipping is also available during signup, pending confirmation and recoverable
link errors. It verifies that the saved local user still exists before recording
local-only completion. It never claims the Connect link is ready, unlinks an
existing account or cancels a confirmation email already sent by Emby. Local TV
sign-in may require the server address. After local-only completion, contact the
administrator to add Connect later; this invitation does not reopen linking.

### Required Connect invitations

Previously saved `connect` invitations retain their behavior: enter local details
and the separate confirmed Connect email together. Wizarr creates the local user
and links its exact ID. `IsNewUserInvitation` asks the invitee to finish signup and
retry; `IsPending` asks them to accept the account-link email and press **I've
confirmed the email — check link**. Neither is shown as ready until verified.
There is no Skip button in this mode.

Signup and unverified states repeat the numbered steps so recipients can recover
without creating another local account. Pending-link confirmation instead asks
them to accept Emby's link email. API failures explicitly say the linking request
failed; a missing Connect account is not assumed from a generic error. This UI
update needs no database migration and does not reset unfinished invitations.

Both paths retain the local password. Checks are manual, with visible in-flight
feedback and disabled submit buttons. Continue in the same browser: its session
holds a random ownership nonce. A code or email alone cannot take over setup.
The completion page links to the normal server guide. Failed provisioning or
linking never consumes an invitation as a successful Connect completion.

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
| `local_ready` with empty Connect email | Optional mode: local account created; waiting for the invitee's choice. |
| `connect_details` | Optional mode: Yes selected, editable prefilled email not yet confirmed. |
| `local_complete` | Optional mode: explicitly skipped Connect after local provisioning; no Connect readiness claim. |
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

## Updating the optional flow

This update reuses the existing journal and mode column; no additional database
migration is needed. Back up the stopped test instance's appdata as usual, pull
the successful GitHub-built image, and recreate the test container. Set the
stack's `EMBY_ACCOUNT_MODE_DEFAULT` to `optional` to opt into the new default if
it currently says `local`. Existing invitations and completed accounts are not
changed. Create a fresh invitation to test the new flow.

Rollback to an earlier feature image requires revoking every invitation saved
with `optional` first (including unused, pending and unlimited invitations).
Older images do not understand this mode and may route it through ordinary
provisioning. Keep appdata backups and restore the matching prior image/database
if needed; restoring a database does not undo Emby users or links. No update or
rollback procedure here authorizes changes to the live installation.

Updated mobile screens:

- [Animated acceptance](../../screenshots/emby-connect/emby-optional-welcome-mobile.png)
- [Connect benefits and choice](../../screenshots/emby-connect/emby-optional-choice-mobile.png)
- [Separate Connect email](../../screenshots/emby-connect/emby-optional-email-mobile.png)
- [Local completion](../../screenshots/emby-connect/emby-optional-local-complete-mobile.png)
