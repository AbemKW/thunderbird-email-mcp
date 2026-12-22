# Gmail provider

Gmail does not use Thunderbird anything. It uses your **own** Google
Cloud OAuth client, Fitbit-style: `client_secret.json` (0600),
paste-back sign-in, Fernet-encrypted refresh-token store. Engine is
IMAP `imap.gmail.com:993` + SMTP `smtp.gmail.com:587`, both XOAUTH2,
scope `https://mail.google.com/` (full mail access; IMAP/SMTP require
it — there is no narrower IMAP scope).

## One-time Google Cloud setup (Abem, ~10 min)

1. console.cloud.google.com → create/select a project (e.g.
   `thunderbird-email-mcp`).
2. APIs & Services → OAuth consent screen: External, app name
   `thunderbird-email-mcp`, your email as support/developer contact.
   Add scope `https://mail.google.com/` if prompted (restricted
   scope; unverified is fine for personal use, see expiry below).
3. APIs & Services → Credentials → Create credentials → OAuth client
   ID → Application type **Desktop app** → Create → Download JSON.
4. Place it on the VPS (and later Alfred's VM) at
   `~/.config/tb-email/client_secret.json`, `chmod 600`. Or point
   `TB_EMAIL_GOOGLE_CLIENT_SECRETS` / `--client-secrets` elsewhere.
   Never commit it; `.gitignore` covers it.

## Sign in each account (paste-back, works over SSH)

```
tb-email auth login --account towlyapp@gmail.com --provider gmail
```

Prints a Google sign-in URL. Open it on any device, sign in as that
account, approve. Browser lands on an unreachable
`localhost:8765` page — expected. Copy the **full address-bar URL**
and paste it back into the terminal. Repeat per account; same client
secret serves all of them. Accounts queued: towlyapp,
abemkibatu101, kibatuwsenbet, darosoyam (all @gmail.com).
tobista.f.belay@gmail.com is dropped — do not sign it in.

Unverified-app warning screen ("Google hasn't verified this app"):
Advanced → Go to thunderbird-email-mcp (unsafe). Normal for a
personal restricted-scope client.

## Testing expiry — publish to Production

While the consent screen is in **Testing** status, refresh tokens
expire after **7 days** and every account needs re-sign-in. Fix:
OAuth consent screen → **Publish app** → In production. Unverified
production apps keep working for personal use (warning screen stays,
100-user cap before verification is required); refresh tokens then
live until revoked / 6 months unused. Verify in week one either way.

## Token storage

Refresh tokens are Fernet-encrypted at
`~/.config/tb-email/tokens/<account>.json.enc` (0600, atomic write).
Key at `~/.config/tb-email/token.key` (0600) or `TB_EMAIL_TOKEN_KEY`
env override. Losing the key = re-sign-in, nothing worse. M365/DSU
tokens keep the earlier 0600 JSON store (proven live; not migrated).

## Gmail semantics

- Folders are labels. `query --folder sent|drafts|trash|junk|all|
  starred|important` resolves via IMAP SPECIAL-USE flags, never
  hardcoded `[Gmail]/...` names (localized).
- Delete copies to Trash then expunges; in Gmail, expunging outside
  Trash/All Mail only removes the label — the Trash copy is what
  actually trashes it.
- Sent mail: Gmail SMTP auto-saves to Sent; the best-effort IMAP
  APPEND copy may duplicate. Check after first send; if duplicated,
  skip append for gmail provider.
- Same message under several labels has different UIDs per folder;
  entry_id includes folder, so ids stay unambiguous.
