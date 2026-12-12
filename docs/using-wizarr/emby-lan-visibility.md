# Emby LAN login-screen visibility

New Emby invitations hide the created account from login screens on the local
network by default. This reduces the account-picker list on household devices.
It does not disable the account, prevent manual sign-in, remove library access,
or establish/change an Emby Connect link. Remote visibility and visibility on
unused devices are separate Emby settings and are preserved.

## Server default and household invitations

Under **Settings → Servers → Edit**, an Emby server has **New Emby users on LAN
login screens**. Choose Hidden by default or Visible by default. Existing Emby
servers start with Hidden for future Wizarr invitations after this update.

When creating an invitation, **Emby LAN login visibility** offers:

- **Use each Emby server's default** (initial selection).
- **Hidden on the LAN** for outside-household users.
- **Visible on the LAN — household user** for accounts that should appear locally.

Wizarr saves the choice for each selected Emby server on the invitation, including
mixed-server invitations. Changing the server default later does not change issued
invitations. The setting applies to local-only, optional Connect, and required
Connect onboarding, including invitations started from an existing user.
For new invitations, Emby visibility is read back before provisioning can finish;
if it cannot be confirmed, onboarding reports a failure instead of claiming success.
Other media servers retain their existing behavior. Invitation Details shows the
saved visibility. A repeated create action reuses its original invitation and
settings; it does not revise a pending invitation's visibility.

Invitations created before this update retain Emby's previous default behavior.
Existing Emby accounts are not changed when the update runs or a server default
is saved. Accounts created directly in Emby also keep Emby's own defaults.

## Existing and manually created users

For an existing user, open **Users → Manage → Edit user**, select the Emby account,
and use **LAN login-screen visibility → Save LAN visibility**. For an account
created directly in Emby, sync Users first so Wizarr knows its exact server/user
ID. Only the selected Emby account is changed, including on linked-account cards.

The editor reads live state from Emby instead of assuming a cached value. Saving
reads the current policy, changes only `IsHidden`, and reads it back before showing
**Visibility confirmed by Emby**. If the connection fails or Emby returns an
unexpected user/policy, the UI explains the problem and offers **Reload visibility**.
A failed confirmation may mean the change was applied; reload before retrying.
No password, API key, or full Emby response is displayed. There is no automatic
bulk rewrite of existing accounts.

Emby distinguishes local from remote connections using its network configuration.
If the LAN account picker does not reflect a saved change, check that Emby is
classifying the client connection as local. The API used is Emby's administrator
[POST /Users/{Id}/Policy](https://dev.emby.media/reference/RestAPI/UserService/postUsersByIdPolicy.html);
`IsHiddenRemotely` and `IsHiddenFromUnusedDevices` remain unchanged.

## Updating and rollback

Back up Wizarr appdata and secrets before pulling the tested stable image.
Migration `20261208_emby_lan_visibility` adds a server default and nullable
invitation snapshots. Existing invitation snapshots stay NULL and existing media
accounts are untouched by migration. No live Emby configuration is changed by
publishing the container.

Downgrading to `20261208_user_server_invites` drops only these new settings and
snapshots, preserving invitations, users, library grants and delivery/action
history. Restoring an appdata backup loses subsequent Wizarr changes. Neither
method reverses policies already saved in Emby: use Emby's own user settings to
change those after rollback. Older images cannot apply the new saved visibility
choices to accounts provisioned after rollback.
