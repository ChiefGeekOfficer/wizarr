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
