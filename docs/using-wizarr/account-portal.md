# Self-service account portal

The portal lets approved users check their media access and recover a forgotten local Emby or Jellyfin password. A portal sign-in grants no access to the Wizarr admin dashboard.

## Member and administrator addresses

After initial setup, the site root opens the member portal at `/account`. Administrators can bookmark `/admin` or use **Administrator sign-in** on the member sign-in page. The older `/login` address still works. Invitations keep their `/j/<code>` links, and members can enter a code at `/join`.

In **Settings → General → Display**, set **Member site name** to the name members should see on the portal and in email. Leave it blank to use the existing display name. This field does not change DNS, the admin site name or the public URL.

To move from an invitation hostname to a member hostname, first configure DNS, HTTPS and the reverse proxy for both names. Keep the old hostname serving existing invitation links. Update **Public Wizarr URL** after verifying the new address. Start sign-in on the new hostname because browser sessions are specific to each hostname.

## Enable access

1. Open **Settings → Invitation email**, enable outgoing mail, enter your SMTP details and set **Public Wizarr URL** to the HTTPS address your users can reach. Save and send a test email. The portal builds links from this address.
2. In **Users**, choose **Manage** on the user’s card. Find **Self-service portal** in **Overview**. Verify the server, username and email with the account owner. Anyone who controls this mailbox can reset the local media password.
3. Turn on the **Self-service portal** switch for each account the person should manage. Only active local Emby and Jellyfin users are eligible. Administrators, LDAP accounts and disabled or expired users are excluded.
4. Share the portal address, for example `https://my.example.com/`. Keep URL query strings out of access logs because confirmation links contain temporary credentials.

## Merge and separate accounts

Matching email addresses suggest a link. They do not automatically combine users or grant password reset access.

1. Open **Users → Suggested merges** or follow **Review matching accounts** after saving a contact email. For different usernames or addresses, choose **Manage → Merge accounts** and search. You can also select cards and choose **Review selected accounts**.
2. Review every account shown, including existing links. A person can have only one account per configured server. Use **Review existing links** for older groups that were matched by email.
3. Verify the mailbox for each eligible account. Existing valid portal approvals carry over. Choose **Enable portal access** or **Reapprove portal access** for any additional accounts you trust. Check the confirmation and choose **Merge accounts**.
4. Sign in again to see the updated portal. Accounts need the same contact email and individual approval to appear together. A merge keeps each address, password, permission, library and watch history unchanged.

To undo a link, open **Manage → Merge or separate accounts**, select **Separate** next to the account, and confirm. This turns off portal access for the separated account and keeps the media account intact. Remove it from playback sync first if necessary. Accounts with matching emails can still appear as suggestions, but refreshing the server list will not merge them again.

## Resolve portal conflicts

One email address can sign in to one person’s approved accounts. If another person already has approval, Wizarr blocks a new approval and leaves the existing sign-in unchanged. A temporarily disabled or expired account with a current approval still reserves its address.

For conflicts created before this check was added, open **Users → Review portal conflicts**. Sign-in stays blocked for those addresses until you confirm who should have access.

- For one person on different servers, choose **Review merge**, verify every account, then confirm the merge.
- For different people or two accounts on the same server, use **Turn off portal access** for the extra account. This also clears that account’s access request. Assign a different verified email before enabling it again.

Once the conflict is resolved, request a new sign-in email. The public page does not reveal which addresses are registered or blocked.

## Sign in and recover a password

Enter your email and choose **Send sign-in code**. If you read your email on your phone and want to sign in on your computer, type the six digits into the original browser on your computer. Alternatively, open the link and confirm on the device you want to use. Opening the link alone does not sign you in.

The code and link expire together after 10 minutes. Using either one, entering five incorrect codes or requesting a replacement in that browser invalidates both. You can resend after one minute. Sign-in requests are limited to three per address in 15 minutes.

A session lasts 30 minutes. On a personal browser, select **Remember this device for 30 days** to return without typing a code each time. A restored session requires **Verify again** before changing your password, email, server access or trusted browsers. **Sign out** forgets the current browser. Under **Trusted browsers**, remove any other browser you no longer use. This does not sign you out of media apps.

Under **Media password**, select the eligible accounts, enter and confirm a new password of 12 to 128 characters, then choose **Save password**. Check each result. If one server fails, retry only that account. Emby Connect credentials stay separate.

For library and permission changes, see [Emby and Jellyfin access synchronization](portal-sync.md).

## Other account tasks

- **Change sign-in email** sends a verification link to the new address. Confirm in the browser where you started the change, then sign in again with the new email. This updates the Wizarr address for the accounts shown.
- **Recent devices** shows recorded playback activity. You cannot revoke device sessions here.

## Optional access requests

New requests are off by default. In **Settings → General → Access Control**, select **Allow portal access requests** and save. Members can then request more time, another library or an invitation to another server. Each account can have one pending request.

On the admin dashboard, select **Review requests** or open **Users**. The oldest pending requests appear first. Edit the account or send the invitation before choosing **Mark complete**. Choose **Decline** to close a request without making any changes. Both buttons record a decision for the member to see in the portal.

In **Manage → Edit user**, choose the server account before updating permissions, expiry or libraries. Permission switches save immediately. For library changes, choose **All libraries** or select specific libraries, then choose **Save libraries**. Contact email applies to the person’s Emby, Jellyfin and local accounts. After changing it, review portal approval in **Overview**.

Turning off requests hides the form and blocks new submissions. Administrators can still review pending requests, and members can see the latest request and decision for each account.

## Troubleshooting and revocation

The sign-in page gives the same reply for eligible and unknown addresses. If no message arrives, check spam, verify SMTP delivery and confirm the exact email and approval under **Users**. After changing the email administratively, reassigning an account or replacing a server, review and re-enable the affected grants.

Turn off the **Self-service portal** switch to invalidate outstanding codes, links, remembered browsers and portal sessions for that account. This leaves the media account and its existing media app sessions intact.

## Optional expiry reminders

Set `PORTAL_EXPIRY_REMINDERS=true` and restart Wizarr to enable reminder emails. The default is off. Keep the scheduler enabled and configure portal email as described above.

The scheduler first checks three minutes after startup, then hourly. For each approved account expiring within seven days, it sends the server name, expiry time in UTC and a link to `/account`. If requests are enabled, recipients can sign in to request an extension. Otherwise the reminder directs them to their administrator. The reminder contains no sign-in token.

Wizarr attempts delivery once per account and expiry timestamp. Extending an account makes the new expiry eligible for its own notice. To avoid duplicates, failed or interrupted submissions are not retried automatically.
