# Self-service account portal

The Member Hub lets approved Plex, Emby and Jellyfin users open their services, find setup instructions and review access. Members can reset eligible local Emby and Jellyfin passwords. A portal sign-in grants no access to the Wizarr admin dashboard.

## Member and administrator addresses

After initial setup, the site root opens the member portal at `/account`. Administrators can bookmark `/admin` or use **Administrator sign-in** on the member sign-in page. The older `/login` address still works. Invitations keep their `/j/<code>` links, and members can enter a code at `/join`.

In **Settings → General → Display**, set **Member site name** to the name members should see on the portal and in email. Leave it blank to use the existing display name. This field does not change DNS, the admin site name or the public URL.

To move from an invitation hostname to a member hostname, first configure DNS, HTTPS and the reverse proxy for both names. Keep the old hostname serving existing invitation links. Update **Public Wizarr URL** after verifying the new address. Start sign-in on the new hostname because browser sessions are specific to each hostname.

## Enable access

1. Open **Settings → Invitation email**, enable outgoing mail, enter your SMTP details and set **Public Wizarr URL** to the HTTPS address your users can reach. Save and send a test email. The portal builds links from this address.
2. In **Users**, choose **Manage** on the user’s card. Find **Self-service portal** in **Overview**. Verify the server, username and email with the account owner. Anyone who controls this mailbox can reset the local media password.
3. Turn on the **Self-service portal** switch for each account the person should manage. Active Plex, Emby and Jellyfin users with valid email addresses are eligible. Administrators, LDAP accounts and disabled or expired users are excluded.
4. Share the portal address, for example `https://my.example.com/`. Keep URL query strings out of access logs because confirmation links contain temporary credentials.

## Configure the Member Hub

Open **Settings → Member Hub** or `/admin/hub`. Set a display name such as Terawhat Hub. The default uses your member site name followed by Hub.

- **Service links** use the External URL saved under **Settings → Servers** in Wizarr, with Plex Web as the fallback for Plex. The Hub never falls back to an internal media server API address. Supply a browser URL or hide a shortcut. Check that any suggested host is reachable by your members.
- **Discover & request** lets members browse and request titles without a second login. [Connect one Seerr instance](seerr-requests.md) to replace the external request shortcuts.
- When discovery is off, **Media requests** uses request services mapped to an approved server. Only HTTPS origins are suggested automatically. For a service behind a path prefix, provide its full public browser address. The request site controls sign-in and permissions. Multiple mappings to the same address produce one link.
- **Help and resources** links are visible to everyone signed in. Use them for a status page, support channel or other shared resources. Never include passwords or access tokens.

Every approved account has a **Setup guide**. To reuse your onboarding content, edit a platform wizard step and choose **Onboarding and portal** or **Portal only**. Existing steps default to **Onboarding only**. Changes apply the next time members open that guide. Guides are shared across all approved accounts on the same platform, independent of invitation bundles. Use reusable instructions and the public server address variable. Avoid invitation codes, one-time actions and private links. The Hub displays read-only text, formatting and safe links.

## Plex accounts

A Plex-only member signs in using the same email code or link as other users once you approve the account. **Manage Plex account** opens Plex for credentials and account settings. Changing the verified Hub address updates the portal contact without changing the Plex profile. Revoking Plex portal access removes this alternate contact. Verify the current address before reapproving.

## Merge and separate accounts

Matching email addresses suggest a link. They do not automatically combine users or grant password reset access.

1. Open **Users → Suggested merges** or follow **Review matching accounts** after saving a contact email. For different usernames or addresses, choose **Manage → Merge accounts** and search. You can also select cards and choose **Review selected accounts**.
2. Review every account shown, including existing links. A person can have only one account per configured server. Use **Review existing links** for older groups that were matched by email.
3. Verify the mailbox for each eligible account. Existing valid portal approvals carry over. Choose **Enable portal access** or **Reapprove portal access** for any additional accounts you trust. For different addresses, leave sign-ins separate or set up shared sign-in as described below.
4. Confirm that all the accounts belong to one person. Choose **Merge accounts** for new groups or **Save access** for existing groups. Sign in again to see the updated portal. Each server retains its own email, password, permissions, libraries and watch history.

To undo a link, open **Manage → Merge or separate accounts**, select **Separate** next to the account, and confirm. This turns off portal access for the separated account and keeps the media account intact. Remove it from playback sync first if necessary. Accounts with matching emails can still appear as suggestions, but refreshing the server list will not merge them again.

### Share sign-in across different email addresses

By default, each sign-in shows only the approved accounts using that mailbox. Existing groups keep this behavior after upgrading.

For example, a member uses one address for Emby and another for Jellyfin. To let either address open both accounts, verify ownership of both mailboxes and enable portal access for both accounts. During a merge, or under **Users → Manage → Review portal access and shared sign-in**, open **Shared sign-in** and choose the primary contact. Confirm the review and save. Anyone controlling either mailbox can now reset both eligible local passwords.

- Sign-in codes and magic links always go to the address entered.
- Announcements and expiry reminders for the shared accounts go to the chosen primary address. A single announcement goes to that address once even when it covers multiple shared accounts.
- Approving a new account does not automatically grant it access to the others. Review the group again after changing approvals.
- To stop sharing, select **Keep sign-ins separate by email** and save. Previous codes, links, sessions and trusted browser credentials for the shared group stop working. Individual portal approvals remain in place.

## Resolve portal conflicts

One email address can sign in to one person’s approved accounts. If another person already has approval, Wizarr blocks a new approval and leaves the existing sign-in unchanged. A temporarily disabled or expired account with a current approval still reserves its address.

For conflicts created before this check was added, open **Users → Review portal conflicts**. Sign-in stays blocked for those addresses until you confirm who should have access.

- For one person on different servers, choose **Review merge**, verify every account, then confirm the merge.
- For different people or two accounts on the same server, use **Turn off portal access** for the extra account. Assign a different verified email before enabling it again.

Once the conflict is resolved, request a new sign-in email. The public page does not reveal which addresses are registered or blocked.

## Sign in and recover a password

Enter your email and choose **Send sign-in code**. If you read your email on your phone and want to sign in on your computer, type the six digits into the original browser on your computer. Alternatively, open the link and confirm on the device you want to use. Opening the link alone does not sign you in.

The code and link expire together after 10 minutes. Using either one, entering five incorrect codes or requesting a replacement in that browser invalidates both. You can resend after one minute. Sign-in requests are limited to three per address in 15 minutes.

A session lasts 30 minutes. On a personal browser, select **Remember this device for 30 days** to return without typing a code each time. A restored session requires **Verify again** before changing your password, email, server access or trusted browsers. **Sign out** forgets the current browser. Under **Trusted browsers**, remove any other browser you no longer use. This does not sign you out of media apps.

Under **Media password**, select the eligible accounts, enter and confirm a new password of 12 to 128 characters, then choose **Save password**. Check each result. If one server fails, retry only that account. Emby Connect credentials stay separate.

For library and permission changes, see [Emby and Jellyfin access synchronization](portal-sync.md).

## Other account tasks

- **Change sign-in email** sends a verification link to the new address. Confirm in the browser where you started the change, then sign in again with the new email. This updates the portal accounts using the address you signed in with. For shared sign-in, other addresses remain unchanged and an administrator must review sharing again.
- **Recent devices** shows recorded playback activity. You cannot revoke device sessions here.

## Administrator changes

In **Manage → Edit user**, choose the server account before updating permissions, expiry or libraries. Permission switches save immediately. For library changes, choose **All libraries** or select specific libraries, then choose **Save libraries**. Contact email applies to the person’s Emby, Jellyfin and local accounts. After changing it, review portal approval in **Overview**.

## Review sign-in activity

Open **Dashboard → Activity log** (`/admin/activity`) and filter by **Portal**. For one person, use **Users → Manage → Recent activity → View full log**. The log starts when this version is installed. Attempts without a matching account appear only in the full log.

- **Sign-in requested** records the mail attempt. Success means the mail server accepted the message. Check for a separate **Code sign-in**, **Magic link sign-in** or **Trusted browser sign-in** to confirm access.
- **Blocked** can indicate missing approval, conflicting approvals or a rate limit. These details stay private to administrators. A request naming an account does not prove who made it.
- Five or more failed or blocked attempts from one IP within 15 minutes can trigger a warning in the log. Shared networks and reverse proxies can group multiple visitors under one IP. Check your [reverse proxy configuration](../getting-started/reverse-proxy.md) when interpreting these warnings.

The log includes timestamps, account names when available, IP addresses and broad browser and platform labels. It omits passwords, verification codes, link tokens and unrecognized email addresses. **Log retention** defaults to 90 days. The background scheduler removes older records daily, so keep it running for automatic cleanup.

## Troubleshooting and revocation

The sign-in page gives the same reply for eligible and unknown addresses. If no message arrives, check spam, verify SMTP delivery and confirm the exact email and approval under **Users**. After changing the email administratively, reassigning an account or replacing a server, review and re-enable the affected grants.

Turn off the **Self-service portal** switch to invalidate outstanding codes, links, remembered browsers and portal sessions for that account. This leaves the media account and its existing media app sessions intact.

## Optional expiry reminders

Set `PORTAL_EXPIRY_REMINDERS=true` and restart Wizarr to enable reminder emails. The default is off. Keep the scheduler enabled and configure portal email as described above.

The scheduler first checks three minutes after startup, then hourly. For each approved account expiring within seven days, it sends the server name, expiry time in UTC and a link to `/account`. The reminder directs members who need more time to contact their administrator. The reminder contains no sign-in token.

Wizarr attempts delivery once per account and expiry timestamp. Extending an account makes the new expiry eligible for its own notice. To avoid duplicates, failed or interrupted submissions are not retried automatically.
