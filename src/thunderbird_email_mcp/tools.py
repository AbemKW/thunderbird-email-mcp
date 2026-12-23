"""Tool implementations mirroring email-mcp's interface.

Sends require an explicit account (email-mcp anti-footgun rule).
Calendar tools are Phase 3 stubs with a clear error: M365 has no
CalDAV and EWS is shutting down; Graph calendar needs scopes the
Thunderbird consent may not grant.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import auth, imap_client, smtp_client
from .config import find_account, load_accounts
from .ids import decode_entry_id

TOOLS = ["list_accounts", "query_emails", "sweep_emails", "read_email", "send_email",
         "draft_email", "edit_draft", "delete_draft", "list_drafts",
         "reply_email", "forward_email", "download_attachments",
         "force_sync", "mark_as_read", "list_calendar",
         "create_calendar_event", "update_calendar_event",
         "delete_calendar_event"]


def _account_for_entry(entry_id: str, account: str | None):
    entry = decode_entry_id(entry_id)
    return find_account(account or entry["account"])


def list_accounts() -> list[dict]:
    return [{"name": a.name, "provider": a.provider,
             "imap_host": a.imap_host, "smtp_host": a.smtp_host,
             # Honest name: a token file can exist while the token is
             # expired/revoked; only a live call proves sign-in.
             "token_file_exists": (a.token_file.exists()
                                   or a.encrypted_token_file.exists())}
            for a in load_accounts()]


def query_emails(filter: str | dict | None = None, limit: int = 20,
                 account: str | None = None, folder: str = "INBOX",
                 order_by: str = "received_desc") -> list[dict]:
    flt = json.loads(filter) if isinstance(filter, str) and filter else filter
    if account:
        return imap_client.query(find_account(account), flt, limit=limit,
                                 folder=folder, order_by=order_by)
    # Limit is per account; truncating the concatenation silently
    # dropped later accounts. Failures name the account, never vanish.
    out: list[dict] = []
    errors = []
    for acct in load_accounts():
        try:
            out += imap_client.query(acct, flt, limit=limit,
                                     folder=folder, order_by=order_by)
        except Exception as exc:
            errors.append(f"{acct.name}: {type(exc).__name__}: {exc}")
    if errors:
        raise RuntimeError("query failed for " + "; ".join(errors)
                           + f" ({len(out)} messages from other accounts "
                           "were not returned; use sweep_emails for "
                           "per-account status)")
    return out


def sweep_emails(received_after: str, account: str | None = None,
                 limit_per_folder: int = 0) -> dict:
    """All folders, bodies, per-account/folder status. Never marks read.
    received_after is ISO 8601 WITH offset (naive is rejected);
    filtering is on INTERNALDATE."""
    accounts = [find_account(account)] if account else load_accounts()
    if not accounts:
        # An empty sweep is a configuration error, not success:
        # callers must not read "no messages, exit 0" as "no mail".
        raise RuntimeError("no accounts configured; run: tb-email "
                           "auth login --account you@example.com")
    result = {"received_after": received_after, "accounts": [],
              "messages": []}
    for acct in accounts:
        try:
            swept = imap_client.sweep(
                acct, received_after,
                limit_per_folder=limit_per_folder or None)
        except Exception as exc:
            swept = {"account": acct.name, "status": "error",
                     "error": f"{type(exc).__name__}: {exc}",
                     "folders": [], "messages": []}
        result["messages"] += swept.pop("messages")
        result["accounts"].append(swept)
    result["messages"].sort(key=lambda m: m.get("received") or "",
                            reverse=True)
    return result


def read_email(entry_id: str, account: str | None = None) -> dict:
    return imap_client.read(_account_for_entry(entry_id, account), entry_id)


def _require_account(account: str | None):
    if not account:
        raise ValueError("account is required for sends (email-mcp rule: "
                         "no default sending account)")
    return find_account(account)


def send_email(to: str, subject: str, body: str, account: str,
               cc: str = "", attachments: list[str] | None = None) -> dict:
    acct = _require_account(account)
    result = smtp_client.send(acct, to=to, subject=subject, body=body,
                              cc=cc, attachments=attachments)
    if result.get("via") == "graph":
        # saveToSentItems already filed it; appending would duplicate.
        result["sent_copy"] = "graph saveToSentItems"
        return result
    # Best-effort Sent copy for SMTP sends.
    try:
        msg = smtp_client.build_message(acct, to=to, subject=subject,
                                        body=body, cc=cc,
                                        attachments=attachments)
        imap_client.append_message(acct, "sent", msg.as_bytes(), "\\Seen")
    except Exception:
        result["sent_copy"] = "failed (mail was sent)"
    return result


def draft_email(to: str, subject: str, body: str, account: str,
                cc: str = "", attachments: list[str] | None = None) -> dict:
    acct = _require_account(account)
    msg = smtp_client.build_message(acct, to=to, subject=subject, body=body,
                                    cc=cc, attachments=attachments)
    return imap_client.append_message(acct, "drafts", msg.as_bytes(),
                                      "\\Draft \\Seen")


def edit_draft(entry_id: str, account: str | None = None, **fields) -> dict:
    """IMAP has no in-place edit: append replacement, delete original."""
    old = read_email(entry_id, account)
    acct = _account_for_entry(entry_id, account)
    result = draft_email(
        to=fields.get("to", old["to"]), subject=fields.get("subject",
                                                           old["subject"]),
        body=fields.get("body", old["body"]), account=acct.name,
        cc=fields.get("cc", old.get("cc", "")),
        attachments=fields.get("attachments"))
    imap_client.delete_message(acct, entry_id)
    return result


def delete_draft(entry_id: str, account: str | None = None) -> dict:
    return imap_client.delete_message(
        _account_for_entry(entry_id, account), entry_id)


def list_drafts(account: str | None = None, limit: int = 20) -> list[dict]:
    acct = find_account(account)
    return imap_client.list_drafts(acct, limit=limit)


def reply_email(entry_id: str, body: str, account: str,
                cc: str = "", attachments: list[str] | None = None,
                reply_all: bool = False, send: bool = True) -> dict:
    """Threaded reply mirroring email-mcp Reply()/ReplyAll().

    Recipients/subject derive from the original, new body sits above
    the quoted original, extra cc is additive and deduped. Threading
    headers (In-Reply-To, References, child Thread-Index) ride in
    the MIME: Gmail sends it via SMTP, m365 via Graph MIME sendMail
    under Mail.Send only -- no Graph read scope, so no admin consent
    (Mail.ReadBasic hit DSU's admin wall 2026-12-22). Drafts append
    to IMAP Drafts with headers intact.
    """
    acct = _require_account(account)
    orig = read_email(entry_id, acct.name)
    from email.utils import getaddresses
    to_addrs = [orig["from"]]
    seen = {a.lower() for _, a in getaddresses(to_addrs)}
    seen.add(acct.name.lower())
    if reply_all:
        for name, addr in getaddresses([orig.get("to", "")]):
            if addr and addr.lower() not in seen:
                seen.add(addr.lower())
                to_addrs.append(f"{name} <{addr}>" if name else addr)
    cc_parts = []
    for header in ([orig.get("cc", "")] if reply_all else []) + [cc]:
        for name, addr in getaddresses([header or ""]):
            if addr and addr.lower() not in seen:
                seen.add(addr.lower())
                cc_parts.append(f"{name} <{addr}>" if name else addr)
    subject = orig["subject"]
    if not subject.lower().startswith("re:"):
        subject = "Re: " + subject
    refs = " ".join("".join(x.split()) for x in
                    [orig.get("references", ""),
                     orig.get("message_id", "")] if x.strip())
    quoted = (body + "\n\n-----Original Message-----\n"
              f"From: {orig.get('from', '')}\n"
              f"Sent: {orig.get('date', '')}\n"
              f"To: {orig.get('to', '')}\n"
              + (f"Cc: {orig['cc']}\n" if orig.get("cc") else "")
              + f"Subject: {orig.get('subject', '')}\n\n"
              + (orig.get("body") or ""))
    msg = smtp_client.build_message(
        acct, to=", ".join(to_addrs), subject=subject, body=quoted,
        cc=", ".join(cc_parts), attachments=attachments,
        in_reply_to="".join((orig.get("message_id") or "").split()),
        references=refs,
        thread_index=smtp_client.child_thread_index(
            orig.get("thread_index", "")),
        thread_topic=orig.get("thread_topic", ""))
    if not send:
        return imap_client.append_message(acct, "drafts", msg.as_bytes(),
                                          "\\Draft \\Seen")
    result = smtp_client.send_message(acct, msg)
    result["in_reply_to"] = orig.get("message_id", "")
    if str(result.get("via", "")).startswith("graph"):
        result["sent_copy"] = "graph saveToSentItems"
    return result


def forward_email(entry_id: str, to: str, account: str,
                  body: str = "", cc: str = "") -> dict:
    acct = _require_account(account)
    orig = read_email(entry_id, acct.name)
    subject = orig["subject"]
    if not subject.lower().startswith("fwd:"):
        subject = "Fwd: " + subject
    text = (body + "\n\n---------- Forwarded message ----------\n"
            f"From: {orig['from']}\nDate: {orig['date']}\n"
            f"Subject: {orig['subject']}\nTo: {orig['to']}\n\n"
            + orig["body"])
    return smtp_client.send(acct, to=to, subject=subject, body=text, cc=cc)


def download_attachments(entry_id: str, account: str | None = None,
                         out_dir: str = "") -> dict:
    acct = _account_for_entry(entry_id, account)
    dest = out_dir or str(Path.home() / "Downloads" / "email-attachments")
    return imap_client.download_attachments(acct, entry_id, dest)


def force_sync(account: str | None = None) -> dict:
    """No local sync engine: force token refresh + IMAP login check."""
    acct = find_account(account)
    auth.access_token(acct, force_refresh=True)
    conn = imap_client.connect(acct)
    imap_client._logout(conn)
    return {"ok": True, "account": acct.name}


def mark_as_read(entry_id: str, account: str | None = None,
                 read: bool = True) -> dict:
    return imap_client.mark_as_read(
        _account_for_entry(entry_id, account), entry_id, read)


_CALENDAR_MSG = ("calendar is Phase 3: M365 has no CalDAV, EWS shuts "
                 "down Oct 2026-Apr 2027, Graph calendar scopes may not "
                 "be in the Thunderbird consent. See docs/PLAN.md.")


def list_calendar(**kw):
    raise NotImplementedError(_CALENDAR_MSG)


def create_calendar_event(**kw):
    raise NotImplementedError(_CALENDAR_MSG)


def update_calendar_event(**kw):
    raise NotImplementedError(_CALENDAR_MSG)


def delete_calendar_event(**kw):
    raise NotImplementedError(_CALENDAR_MSG)


DISPATCH = {name: globals()[name] for name in TOOLS}
