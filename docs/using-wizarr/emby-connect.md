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
4. Confirm the editable **Emby Connect email**, then choose **Create Emby
   Connect account**. Wizarr saves that address and opens Emby's signup in a new
   tab. The page explains that it will attempt linking when you return. Create
   the separate Connect account using that same address and confirm its email.
   Existing account holders can choose **Finish setup** directly; no readiness
   checkbox is needed in this optional flow. The older required-Connect form
   retains its existing acknowledgment for compatibility.
5. Return to the invitation. After an explicitly started signup handoff and an
   observed switch away from the tab, Wizarr makes **one automatic attempt** to
   link the exact local user and verify access. A return event cannot prove that
   signup finished; coming back early can therefore produce a not-ready/retry
   screen. It never loops link requests or resends email on every tab switch.
   If Emby requires account proof, Wizarr prepares the PIN automatically. Enter
   it on Emby's hosted PIN page and return; 15-second checks finish verification.
   If Emby sends a separate server-access confirmation email, accept that too;
   signup confirmation and permission to access this server are distinct steps.
   There is no separate Link or start-Verify button in the normal new flow.
   If the popup is blocked, JavaScript/storage is unavailable, or you use another
   browser for signup, the page keeps an **Open Emby signup** link and a manual
   **Finish setup** fallback. Keep the original invitation/browser session.
6. After verification, follow the **each TV** instructions: open Emby, choose
   Connect/PIN, open the address shown by that TV on the phone (usually
   `https://emby.media/pin`), sign in to Connect there, and enter the TV's PIN.
   Choose the server. Repeat on every TV; no server URL entry is needed.

Skipping is also available during signup, pending confirmation and recoverable
link errors. It verifies that the saved local user still exists before recording
local-only completion. It never claims the Connect link is ready, unlinks an
existing account or cancels a confirmation email already sent by Emby. Local TV
sign-in may require the server address. After local-only completion, contact the
administrator for an existing-account setup link (below); this invitation does
not reopen linking.

## Add Connect after joining

In **Users**, find the existing **Emby** account. Wizarr checks its exact Emby ID
before offering **Set up Emby Connect**. The same live status appears in the user
details/editor. It is Emby-specific;
an account on Plex must first join Emby through the separate server invitation.

1. Check or correct the recipient email and choose **Generate setup link**.
2. Copy the personal link, or explicitly send it using the saved invitation SMTP
   settings. Generating a link never sends an email. SMTP acceptance means the
   provider accepted submission, not that the message reached the inbox.
3. The recipient opens it, confirms the editable Connect email, and either
   creates/confirms a separate Connect account or chooses **Finish setup** if
   they already have one. The signup return, automatic checks/countdown and
   account-specific PIN verification work as described above.
4. Reopen this user's setup panel to see saved progress, the **ECS-N** support
   reference, last check and sanitized API/mail diagnostics. Opening or refreshing
   the panel performs a read-only check of the current Emby link; saved setup
   history is shown separately. Completion means access to the exact existing
   Emby account was verified.

The initial status is **Checking Connect**. Setup is available only after a valid
read-back reports no link. Existing links show **Connect linked**, saved pending
responses show **verification pending**, and matching account-specific completion
evidence shows **Connect verified**. A saved verified record alone is insufficient:
the current remote user ID, Connect name and link type must still match. A newer
pending attempt supersedes older proof. A link name alone never proves email
confirmation or recipient access.

Linked users do not get the setup action or setup-email button. If access has not
been verified through Wizarr, the administrator may deliberately issue a separate
**verification** link. That recipient sees a PIN verification journey, without
signup or a new account form. Its saved Connect-name checkpoint prevents relinking
if the remote link is removed or changed before the recipient opens it.

Every Generate and Send action independently repeats the live check; a stale
page or direct POST cannot bypass it. An unavailable/malformed response, disabled
account, changed identity, active operation, or unfinished original invitation
blocks new issuance and email. Retry/refresh status is available, and existing
history and revocation remain accessible during an Emby outage. None of these
read-only admin checks create users, link accounts or send mail automatically.

This dedicated link uses the exact saved Emby user ID. It never creates a user,
asks for a new local password, changes library permissions/expiry, or consumes
another invitation. The original completed invitation and its history remain
unchanged. An established Connect link is verification-only; Wizarr never replaces
it. If the account or server binding changes, the setup becomes unavailable.

Links expire after seven days. Keep them private; the first valid setup submission
binds the link to that browser, while email previews/GET requests do not claim it.
Repeated generation reuses a compatible, usable outstanding record, including its
original recipient. Expired/completed/revoked or incompatible records remain in
history and are not silently replaced. To correct an issued recipient, recover a lost browser, or replace an
expired/completed link, explicitly **Revoke** it and generate a new one. Revoking
only invalidates setup access; it does not unlink Connect or delete the account.
An active setup/mail operation must finish (or its ten-minute lease expire)
before revocation. Replayed generation/send actions cannot issue duplicate links
or resend mail; uncertain delivery requires a deliberate new send.

The admin live-status correction needs no new migration. Back up appdata and
update the container normally. Rolling back only that correction restores the
older unconditional setup button and removes the fresh issuance/email guards;
avoid issuing existing-user links on that older build. Open verification-only
links use the new `verify_ready` state and need the corrected build to finish.

### Updating and rolling back existing-account setup

Migration `20261208_existing_connect` follows `20261208_connect_checks`. It adds
three dedicated tables for setup, issuance actions and email delivery receipts;
it does not rewrite existing users, invitations or onboarding journals. The
container entrypoint applies it. Back up the stopped container's entire appdata,
including `secrets.json`, before pulling the tested image. Keep dev data separate.

To roll back this feature, stop setup traffic, retain the setup history securely,
and revoke outstanding links. Restore the matching prior image/database backup,
or test `flask db downgrade 20261208_connect_checks` on a copy before reverting;
that downgrade removes only the three new tables. Dedicated setup codes cannot
be redeemed as ordinary invitations in older code. Database rollback does not
undo any Connect link already made on Emby. Reconcile those by saved user ID;
never automatically unlink/delete them. No live deployment is part of this work.

Emby's Link API has no documented compare-and-set operation. Wizarr checks for an
existing link and serializes its own operations, but cannot make that check atomic
with a separate administrator changing the same account directly in Emby.

### Required Connect invitations

Previously saved `connect` invitations retain their behavior: enter local details
and the separate confirmed Connect email together. Wizarr creates the local user
and links its exact ID. `IsNewUserInvitation` asks the invitee to finish signup and
retry; `IsPending` asks them to accept the account-link email and verify with the
password-free Connect PIN step. Neither is shown as ready until verified.
There is no Skip button in this mode.

Signup and unverified states repeat the numbered steps so recipients can recover
without creating another local account. Pending-link confirmation instead asks
them to accept Emby's link email. API failures explicitly say the linking request
failed; a missing Connect account is not assumed from a generic error. The new
checks migration preserves unfinished invitations and adds nullable checkpoints.

Both paths retain the local password. Manual checks remain available, including
without JavaScript, with visible in-flight feedback. Continue in the same browser: its session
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
  the response schema is unspecified. Historical Emby source uses it for guest
  invitations, not linked-user confirmation. It is **not used as verification**;
  another person's invitation cannot block this user's completion.
- [Emby team's multi-step explanation](https://emby.media/community/topic/70281-trying-to-sign-in-to-emby-connect/):
  historical signup invitations did not finish server linking; a second invitation
  after signup was necessary. This is historical evidence, not a current guarantee.
- [November 2025 API report and staff response](https://emby.media/community/topic/144199-response-code-for-connectlink/):
  an unknown email on 4.9.2.6 returned HTTP 500/NotFound. Therefore an unknown email
  cannot reliably be promised a signup email. A 500 stays a generic retry/signup/
  support state, never an assertion that the email is invalid or that mail was sent.

Verification requires either a saved link response with both `IsPending=false`
and `IsNewUserInvitation=false`, plus an exact-user read-back with the saved
Connect name and `LinkedUser` type; or successful account-specific PIN proof.
`LinkedUser` and a name alone are insufficient: Emby can set those before email
confirmation. Existing incomplete journals with unknown response flags need PIN
proof. Previously completed invitations are not reopened by the migration.

For PIN proof, Wizarr uses Emby's hosted sign-in; the Connect password never
passes through Wizarr. A confirmed PIN provides an in-memory Connect token. Wizarr
selects the configured server's exact system ID, exchanges that server's access
key for a local token, and checks the exact provisioned local ID and `/Users/Me`.
The saved Connect-name checkpoint must match. If the original response checkpoint
was lost, the authenticated Connect profile must match that local account's
Connect name before a new checkpoint is recorded. The local token is logged out
best-effort. No token is saved, logged, or returned to the browser. The server's
administrator key is never used as evidence that the recipient has access.
An existing link is never overwritten and no other local user is adopted.

## Automatic checks

The countdown starts at 15 seconds. Checks pause while the tab is hidden or the
browser is offline, resume when it returns, and back off after errors. After ten
minutes they pause with a **Resume automatic checks** button. A shared database
throttle and operation lease prevent multiple tabs/workers from overlapping checks
or racing manual setup. Session ownership and CSRF protection also apply to polls.

Status polling never creates users, changes policy, links accounts, or resends email.
The separate one-shot return request is authorized by the explicit signup action;
it consumes the saved waiting state before making the link request. Reloads,
multiple tabs and interrupted responses cannot replay that automatic attempt.
After explicit PIN sign-in, polling performs the one-time token exchange and
best-effort logout described above. Signup still happens at Emby; detecting a
missing link shows an explicit linking action rather than repeatedly emailing
Emby. A pending link without PIN proof remains pending, even if all guest
invitations disappear. Automatic checks therefore close the manual-only gap,
without claiming that waiting alone can create or confirm a Connect account.

## Administrator progress

Invitation cards show saved Connect progress: not started, choosing an account,
waiting for signup, finishing setup, awaiting PIN verification, verified, local
only, retry needed, or administrator review. **Details → Connect progress** shows
per-recipient status and EC reference; reusable invitations summarize verified,
local-only and unfinished counts. Completed invitations remain visible under
Used/All. **Refresh status** updates progress and the badge from Wizarr's database
only. It makes no Emby call and does not retry onboarding.

The signup label describes Wizarr's last saved step, not Emby's central account
state. It never claims that a recipient has completed signup or confirmed email.
PIN waiting/expired labels reflect the stored challenge; only successful proof or
the known confirmed link response marks the exact account verified.

## Administrator diagnostics

Open **Invitations → invitation details → Setup diagnostics**. Each setup shows
its `EC-N` reference, saved phase, whether an exact Emby user ID was saved, last
check, original pending/signup flags, and last failure category/time/HTTP status.
Messages distinguish connection failures, TLS, timeouts, permission failures,
malformed responses, account mismatches, and PIN verification failures. They omit
API keys, tokens, passwords, raw responses and exception text.

**Check Emby connection** performs one authenticated, read-only users request
against that invitation's configured server. It can identify a stale address or
port and API access problems; it does not prove a Connect link or retry setup.
A successful probe does not erase the historical failure. Opening the panel alone
makes no remote request. Diagnostic probes and setup details require an admin
session; they are not available through a public support-reference lookup.

No live Emby requests were made while developing this change. The existing pilot
proves the link endpoint works on that installation, but does **not** validate new
Connect signup, pending confirmation, or the new PIN proof on that server. These remain
required staging/pilot checks before production rollout. TV PIN support and app
licensing vary by Emby app/device; a verified link does not prove playback works.

## Retry and support behavior

The `emby_connect_onboarding` table journals ownership, invitation/server IDs,
contact/Connect emails, exact Emby ID, local Wizarr user ID, operation state and a
short-lived lock. It also stores sanitized diagnostics and verification checkpoints.
It does not store passwords, API tokens, or full API responses. An active PIN and
its random device ID are encrypted using the installation's persistent secret,
bound to the journal/server/user, and usable for at most ten minutes. The challenge
is consumed before authentication exchange and cleared on completion, expiry
checks, or replacement. Inactive expired rows may retain encrypted material until
revisited; the ten-minute limit is a validity limit, not a background deletion job.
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

For support reference **EC-N**, use Setup diagnostics first. If necessary, inspect
journal row `id=N` in an administrator-only database session. Never expose this table as a public lookup. Verify the exact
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
   Verify a pending link using the Connect PIN step and test a wrong-account PIN.
   Do not paste API responses/tokens into tickets.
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

## Original implementation review evidence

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

## Earlier optional-flow update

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


## Updating automatic checks and diagnostics

Revision `20261208_connect_checks` follows `20261208_emby_lan_visibility` and adds
ten nullable journal columns: diagnostics, last-check time, the two response
flags, encrypted PIN challenge/time, and verified-at time. The normal container
entrypoint applies it. Back up the stopped container's entire appdata, including
`secrets.json`, before updating. Keep production and dev appdata separate.
Existing local-only invitations and completed setups keep their behavior. An
unfinished older Connect setup has unknown response flags and must use PIN proof;
no bulk relinking or user creation occurs during migration.

To roll back just this update, stop invitation traffic and restore the matching
previous image and database backup. Alternatively, after backup and a staging
test, downgrade to `20261208_emby_lan_visibility` before starting the older image;
this removes only these ten columns. Retain the onboarding journal and reconcile
remote users by saved ID. Reverting restores the previous manual-only checks and
weaker pending-list verification, so keep incomplete Connect onboarding paused
until a corrected image is installed. Remote accounts/links are not undone by a
database rollback. No live server update is performed by this coding task.

Current review captures:

- [Automatic countdown on phone](../../screenshots/emby-connect-polling/connect-automatic-countdown-phone.png)
- [Account-specific PIN verification](../../screenshots/emby-connect-polling/connect-pin-verification-phone.png)
- [Administrator setup diagnostics](../../screenshots/emby-connect-polling/admin-setup-diagnostics.png)

Validation for the automatic-checks update: **1,981 tests passed locally**,
including 24 Connect/diagnostics browser cases, 46 PIN protocol tests, 19 PIN
route/ownership/lease cases, and the migration round trip. Ruff, template
formatting, and the frontend asset build passed. Browser screenshots use fake
Emby transport; real new-account signup and PIN confirmation remain pilot checks.


## Updating the simpler signup return flow

This update needs no schema migration. It adds the saved `connect_waiting` state
between confirming the Connect email and starting the link. Existing invitations
and completed users are preserved. Previously open forms with the original `link`
action and acknowledgment remain supported. Existing account holders and
recoverable setup states use one Finish setup action; when needed, it also
prepares PIN verification under the same operation lease.

Automatic return handling is scoped to this invitation/attempt and expires after
30 minutes. It requires an explicit signup click followed by a hidden-to-visible
tab transition. Opening the invitation initially never starts linking. Server-side
state consumption makes the operation one-shot even if the browser repeats the
request. An interrupted automatic attempt needs an explicit retry; the existing
journal still prevents duplicate users and link replacement. Emby may still need
email confirmation or PIN sign-in; neither step is claimed to be automatic.

Back up appdata before updating the container. No live deployment is performed by
this coding task. Older images do not present the new waiting state correctly;
if reverting, pause unfinished invitations and retain the current image for their
completion, or restore the matching image/database backup and reconcile saved
remote user IDs. A rollback never undoes an Emby user or link automatically.


Updated review captures:

- [Simplified Connect choice and email](../../screenshots/emby-connect-simple/connect-simple-email-phone.png)
- [Signup return and fallback](../../screenshots/emby-connect-simple/connect-signup-return-phone.png)
- [Automatically prepared PIN](../../screenshots/emby-connect-simple/connect-pin-verification-phone.png)
- [Administrator progress](../../screenshots/emby-connect-simple/admin-connect-progress.png)

Focused validation covers 39 return/replay/backend cases, 49 administrator
progress/list regressions, and 32 public/admin browser cases. Browsers exercise
native submit actions, blocked popup and no-JavaScript fallback, real signup tab
handoff, no linking on initial load/reload, one-shot return, PIN outcomes and
read-only admin refresh. Screenshots and automated Emby tests use fake transport;
the real signup/email/PIN flow still needs a pilot on the configured server.

## Existing-account setup review evidence

Local validation includes the full 2,081-test non-browser suite and 80 browser
regressions, plus the final 25 admin/issuance cases and 10 existing-account browser
cases after modal/diagnostic refinements. Migration upgrade/downgrade preserves
completed invitations and existing users. Ruff, template formatting and frontend
asset build pass. API and SMTP transports are fake; no real account or email was
changed. The GitHub image workflow repeats the complete current suite and checks
real-container first boot, migrations, admin signup and restart before promotion.

- [Existing-account email screen](../../screenshots/emby-existing-connect/existing-account-email-phone.png)
- [PIN verification](../../screenshots/emby-existing-connect/existing-account-pin-phone.png)
- [Verified TV instructions](../../screenshots/emby-existing-connect/existing-account-complete-phone.png)
- [Admin setup and email](../../screenshots/emby-existing-connect/admin-existing-account-setup-desktop.png)
- [Admin completed status](../../screenshots/emby-existing-connect/admin-existing-account-complete-desktop.png)

For the first live pilot, select one existing Emby test user, record its remote ID,
libraries and expiry, and complete a setup link. Confirm those values remain
unchanged, no second user appears, and Connect/PIN discovers the server on a TV.
Keep the local password available as a fallback during this pilot.

## Admin status request behavior

User cards check Emby once when they become visible, including while scrolling
inside the Users panel. Offscreen cards say **Waiting to check when visible**;
**Checking current Emby status** appears only after a request starts. Successful
responses replace the message with the account status and check time.

Refresh is disabled while a request runs and repeated clicks are not queued.
A browser/network error, timeout (15 seconds), or response without a status result
clears the checking message and enables **Retry status**. Previously available
setup/verification actions stay disabled until a fresh check succeeds. This admin
check is on visibility or explicit refresh, not continuous polling; recipient PIN
verification retains its separate automatic countdown.

Browser captures: [request running](../../screenshots/emby-connect-request-state/status-checking-desktop.png) · [failed request with retry](../../screenshots/emby-connect-request-state/status-retry-desktop.png).

This UI correction needs no migration. Reverting the image restores the earlier
visibility/label bugs but does not change accounts or saved verification evidence.

## Live admin status review evidence

The status correction is covered by exact-ID read-back tests, matching and stale
verification evidence, malformed responses, account/connection changes during
requests, unfinished original invitations, and direct Generate/Send bypass tests.
Browser tests cover checking, linked, pending, verified, unavailable/retry, stale
pages, all three user entrypoints, and verification-only PIN sign-in with no new
link request. The admin UI and service use the same saved-record eligibility check;
incompatible or terminal records show revoke/review guidance instead of a
button that is guaranteed to fail. Real Emby and SMTP services are not contacted
by these tests.

- [Verified user card](../../screenshots/emby-connect-admin-status/user-card-verified-desktop.png)
- [Already linked account](../../screenshots/emby-connect-admin-status/account-status-linked-desktop.png)
- [Unavailable server](../../screenshots/emby-connect-admin-status/account-status-unavailable-desktop.png)
- [Verification-only PIN](../../screenshots/emby-connect-admin-status/existing-link-verification-pin-phone.png)
