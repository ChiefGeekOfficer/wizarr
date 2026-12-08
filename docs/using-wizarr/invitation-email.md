# Recipient notes and invitation emails

**New Invite → Recipient (optional)** accepts a name/label, email address and
private admin note. The name and note appear only to administrators; they are not
included in the email or acceptance screen. Search invitations by name, email,
private note, code or recipient username. Open **Details** to read the note and
email status. These fields describe the invitation, not the media user's account.

Use a **single-use** invitation when entering a recipient email. Shared reusable
links cannot carry a personal email prefill. Existing invitations remain unchanged
and no email is sent automatically when installing this update.

## Configure outgoing email

Open **Settings → Invitation email** and enter:

- **Public Wizarr URL:** the address invitees can open outside your home, such as
  `https://invite.example.com`. Include a reverse-proxy subpath if applicable.
  Emailed links and the admin copy buttons use this address, even when you access
  the admin UI through Unraid's LAN address.
- **SMTP host/port/security:** your provider's outgoing mail settings. STARTTLS
  normally uses port 587; implicit TLS normally uses 465. Certificate verification
  is enabled. Unencrypted mode is only for a trusted relay without credentials.
- **SMTP username/password:** use the provider's SMTP or app password. OAuth-only
  sending providers need an SMTP relay; this feature does not implement OAuth.
- **Sender email/name:** an address your provider permits you to send from.

Enable invitation email and save. Saving never sends a message. A blank password
field retains the existing password; the explicit removal checkbox clears it.
The password is encrypted with a key derived from Wizarr's persistent secret and
is not returned to the browser or logged. Protect and back up the database and
`database/secrets.json` together (or retain your configured `SECRET_KEY`). Changing
that secret requires re-entering the SMTP password. Use HTTPS for remote admin
access when entering credentials.

Create an invitation with a recipient email and check **Email this invitation
when created**. Alternatively, leave it unchecked and use **Send invitation
email** in the saved invitation's Details. This uses the configured SMTP transport,
not the broadcast notification agents. Messages contain the existing invitation
link; sending does not create a media user or consume the invitation.

## Test the saved settings

After saving and enabling email, use **Send a test email** on the same settings
page. Enter a mailbox you can inspect. The test uses the exact same SMTP sending
path as invitations and only the saved configuration; changing a field without
saving it does not affect the test. No invitation or media account is created.

The result identifies connection, TLS, login or submission failures and shows a
numeric SMTP rejection code when available. It never displays provider reply
text, passwords or API keys. The saved receipt includes the actual server/port,
security mode, envelope sender, recipient, UTC time and Message-ID. Changing
settings later does not rewrite those historical details.

**SMTP accepted** confirms that your outgoing server accepted the message, not
that the destination mailbox received it. Look for **Wizarr test email** in the
recipient inbox and Junk folder. If missing, search your provider's outgoing
logs using the receipt, and check the sender's mailbox for a bounce. Deferred or
rejected delivery can happen after acceptance; Wizarr has no provider webhooks
or mailbox access to observe it. Receipt of one test also does not guarantee
future inbox placement. Test messages contain no invitation link, so filters
may treat the invitation message differently.

For MXroute, open **Management → Subscriptions → Open control panel → Advanced →
Email Logs**, choose your domain, Outgoing and the time range, and search for the
recipient. Its alpha log viewer can be incomplete: no result does not prove
nothing was sent, and a Delivered result does not prove inbox placement. See
[MXroute's Email Logs guide](https://docs.mxroute.com/docs/panel/email-logs.html).

Interrupted tests display **unconfirmed** rather than automatically retrying.
Replaying the same submitted action returns the original receipt. To send another
message deliberately, use the new test button action. Test requests are limited
to five per minute. Diagnostic receipts are stored in the database and contain
sender/recipient metadata; protect them with the rest of appdata.

Future invitation sends also retain a Message-ID and sender under **Details →
Delivery troubleshooting**. Older sends have no stored trace metadata; it is not
reconstructed from settings that may since have changed.

## Delivery and retries

- **Sent:** the SMTP server accepted the message. This is not inbox delivery or
  proof that it avoided spam. There is no bounce or read tracking.
- **Failed:** the connection/authentication failed or the server rejected the
  message. The invitation is retained; fix the settings and send the same link.
- **Unconfirmed:** the connection or application stopped before delivery could
  be confirmed. Check with the recipient before deliberately resending.
- **Sending:** a send is in progress. Refresh to check it. After two minutes an
  interrupted send displays as unconfirmed; nothing is resent automatically.

Duplicate form submissions reuse the saved invitation. Used send tokens cannot
send again, including after a later resend. Intentional resends use a new token,
require at least one minute between attempts, and keep the same invitation/code.
Expired or consumed single-use invitations cannot be emailed. Close/reopen New
Invite if an action token has expired (24 hours).

Email is not an identity check: anyone holding the invitation link can see its
prefilled recipient email and redeem it under the normal invitation rules. Keep
links private. Sending to the wrong address cannot be undone; delete/revoke that
invitation and create a new one.

## Emby Connect

The recipient's email prefills the account form and, if they choose Connect, its
email field. They can correct it and must separately confirm the email associated
with their Emby Connect account. This removes retyping; it does **not** create a
Connect account or establish a link in advance. Linking still uses the exact local
user ID after provisioning and follows the existing signup/confirmation checks.
Wizarr never requests a Connect password. See the [Connect journey](emby-connect.md).

## Update and rollback

Pull the development image only after its GitHub tests/build have passed. Keep
the dev stack separate from production. Before updating an existing installation,
stop Wizarr and back up its entire appdata directory, including secrets. Startup
migration `20261208_invitation_delivery` adds nullable recipient/delivery fields,
a unique creation key, and a table of consumed send keys. Existing invitations,
library selections and Connect journals are preserved. Email defaults to disabled.

For rollback, stop Wizarr, restore the pre-update appdata backup and use the prior
image. That loses changes made after the backup and does not recall emails or
remove users already created on media servers. Controlled Alembic downgrade to
`20261207_emby_connect` is tested for association/journal preservation but discards
all new invitation metadata/delivery history; prefer the backup route for Unraid.
There is no deployment or live SMTP/Emby configuration change in the code update.

The test-email update adds migration `20261208_invitation_email_test`, which
creates a diagnostic-receipt table and adds nullable trace fields to existing
send attempts. Existing invitations, users, settings and send keys are preserved.
Downgrading to `20261208_invitation_delivery` removes these new diagnostics only;
use the same stopped-container appdata-backup procedure before updating.


## Invite an existing user to another media server

In **Users**, choose **Invite to another server** on an individual user card or
in **User Details**. The normal invitation dialog prefills the known email and
nickname/username as the private recipient label. Correct either before creating;
a user without an email can still receive a copied link. Email delivery is opt-in.

Select one destination server, its enabled libraries, access duration, expiry,
and Emby account mode where applicable. Servers already represented by the
user's known linked accounts are excluded. For Plex, Emby and Jellyfin, at least one enabled library is required. Leaving
the picker untouched saves the currently enabled libraries on the invitation;
later server-default changes do not expand that selection. Source library permissions, passwords,
access tokens and account expiry are never copied. Existing source access remains
unchanged. The recipient completes normal destination onboarding; an invitation
email does not itself provision an account or link Emby Connect.

**User Details → Invitations to other servers** shows Pending, Accepted, Expired,
or Setup in progress. This is administrative provenance, not proof that the
person redeeming the link owns the original account. No new account-linking rule
is introduced. Names/notes and source-account information stay admin-only.

A second action for the same user and destination reuses an outstanding invitation
and its original permissions/email; it does not send another message. Manage
copying, deliberate resend or revocation from **Invitations**. After an ordinary
invite is used or expires, another can be created if that destination is still
eligible. An unfinished Emby Connect setup retains the original invitation even
after expiry; review that setup before revoking it and starting again. Existing
destination accounts still follow normal onboarding collision handling; email
matching never authorizes replacing an account.

Migration `20261208_user_server_invites` adds nullable source provenance and a
unique pending-invitation key, plus a table of consumed form actions. Replaying
an action returns its original invitation, even after acceptance or expiry; if
that invitation was deleted, the action asks you to reopen the user. Existing
invitations keep NULL values. Deleting
the source user retains the invitation but removes its source reference. Back up
appdata and secrets before updating. Downgrade to `20261208_invitation_email_test`
removes this provenance/deduplication metadata (including consumed form actions)
and preserves invitations, grants,
and delivery history; previously emailed links remain valid. Restoring a backup
also discards subsequent changes, and neither rollback method reverses remote
accounts or sent messages. As with other releases, stable promotion publishes an
image; it does not deploy to Unraid.
