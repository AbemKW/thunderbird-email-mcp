# Plan — thunderbird-email-mcp

## Phase 0: DSU consent test (gate for everything)
One sign-in by Abem, no IT request:
- Install Thunderbird Release (not ESR; ESR 153 lacks Graph) on VPS,
  Xvfb + VNC over tailnet, or run auth helper locally first.
- Add DSU account; watch for admin-approval screen.
  - Pass: user consent allowed -> token engine viable.
  - Fail: stop, fall back to Power Automate / forwarding research.
- Also verify IMAP enabled on mailbox (tenant can disable per-mailbox)
  and Conditional Access does not block IMAP OAuth / device code.

## Phase 1: Token engine + read tools
- OAuth auth-code + PKCE (localhost redirect) or device code, using
  Thunderbird public client ID 9e5f94bc-e8a4-4e73-b8be-63364c29d753,
  scopes IMAP.AccessAsUser.All, SMTP.Send, offline_access.
  Note: using Thunderbird's client ID outside Thunderbird is common
  practice (mbsync/msmtp ecosystem) but is still impersonation-adjacent;
  cleaner long-term is Abem's own Azure app registration if tenant
  allows user registration. Decide with Abem before shipping.
- Refresh token storage: 0600 file under ~/.config/tb-email/,
  never in repo, never logged. Access token minted per session (~1h).
- IMAP: query (server-side SEARCH + client filter for Mongo-style
  filters), read, mark_as_read, download_attachments, list_accounts
  (from config), drafts folder ops.
- Multi-account: DSU + Gmail (Google OAuth separate client) + others
  from current email-mcp account list.

## Phase 2: Send tools
- SMTP XOAUTH2 send/reply/forward/draft (APPEND to Drafts/Sent).
- Threading headers In-Reply-To/References preserved.
- Account required on every send (email-mcp rule).

## Phase 3: Calendar
- Try Graph Calendars with same token; if consent scopes lack it,
  Thunderbird Graph calendar local storage read; write may stay
  laptop-only. No EWS (dies Apr 1 2027), no CalDAV on M365.

## Phase 4: Deploy
- VPS: systemd user service or stdio via Claude Code .mcp.json.
- Alfred VM: same install, second refresh token per account
  (separate grants, revocable independently).
- Replace bridge-email.sh ops with tb-email CLI equivalents.

## Gotchas / bugs to design around
- Admin consent wall: tenant may require admin approval for
  Thunderbird app; Abem will not request -> Phase 0 gate.
- IMAP disabled per-mailbox / CA policies blocking IMAP or device
  code (Microsoft rolling out device-code block since Mar 2025).
- Refresh token lifetime: 90-day inactive max; regular use keeps it
  alive; password change / CA sign-in frequency can kill it ->
  re-auth must be one command, error must say so plainly.
- Thunderbird profile route: GUI prompts, profile lock, .msf drift,
  headless token-expiry dialogs. Avoid as primary.
- Token extraction from Thunderbird profile (logins.json/key4.db):
  credential-shaped, brittle across versions. Avoid; do own OAuth.
- IMAP UID validity changes invalidate entry_ids; encode UIDVALIDITY
  and error clearly instead of reading wrong mail.
- Folder names localized / special-use flags: use SPECIAL-USE
  (\\Drafts \\Sent \\Trash) not hardcoded English names.
- Gmail: different OAuth client + app verification; IMAP XOAUTH2
  works, labels != folders, drafts/sent semantics differ.
- SMTP.Send scope vs IMAP scope are separate grants; test both.
- Rate limits: Exchange IMAP throttling; cache folder listings,
  avoid full-mailbox scans in query defaults.
- Attachments: size caps, path traversal in filenames.
- Send-as / shared mailboxes not supported initially.

## Sources (Dec 2026)
- Thunderbird Graph announcement, EWS shutdown Oct 2026-Apr 2027,
  ESR vs Release: https://blog.thunderbird.net/2026/09/thunderbird-desktop-new-protocol-support-microsoft-graph-api/
- M365 IMAP OAuth with Thunderbird client ID:
  https://github.com/UvA-FNWI/M365-IMAP
- m365auth token helper pattern: https://pypi.org/project/m365auth/
