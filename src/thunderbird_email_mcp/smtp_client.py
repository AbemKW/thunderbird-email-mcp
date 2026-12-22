"""Send: Microsoft Graph sendMail for m365, SMTP XOAUTH2 for Gmail.

Account required by callers, no default. DSU's tenant disables SMTP
client authentication (535 SmtpClientAuthentication is disabled), so
m365 sends must not use SMTP; Graph Mail.Send is the route there.
"""
from __future__ import annotations

import base64
import mimetypes
import smtplib
import urllib.parse
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path

import httpx

from . import auth
from .config import Account

GRAPH_SENDMAIL_URL = "https://graph.microsoft.com/v1.0/me/sendMail"
GRAPH_MESSAGES_URL = "https://graph.microsoft.com/v1.0/me/messages"


def build_message(account: Account, *, to: str, subject: str, body: str,
                  cc: str = "", attachments: list[str] | None = None,
                  in_reply_to: str = "", references: str = "") -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = account.name
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body)
    for path in attachments or []:
        p = Path(path)
        ctype, _ = mimetypes.guess_type(p.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(p.read_bytes(), maintype=maintype,
                           subtype=subtype, filename=p.name)
    return msg


def _recipients(header: str | None) -> list[dict]:
    out = []
    for name, addr in getaddresses([header or ""]):
        if addr:
            email = {"address": addr}
            if name:
                email["name"] = name
            out.append({"emailAddress": email})
    return out


def _graph_payload(msg: EmailMessage) -> dict:
    # Graph JSON sendMail accepts only x- custom internetMessageHeaders;
    # In-Reply-To/References would be rejected or dropped, silently
    # unthreading the reply. Refuse instead of sending unthreaded.
    for header in ("In-Reply-To", "References"):
        if msg[header]:
            raise RuntimeError(
                f"Graph sendMail cannot set {header} (only x- custom "
                "headers); use reply_email, which resolves the "
                "original in Graph and calls /me/messages/{id}/"
                "reply|replyAll")
    body_part = msg.get_body(preferencelist=("plain",))
    body = body_part.get_content() if body_part is not None else ""
    message = {
        "subject": str(msg["Subject"] or ""),
        "body": {"contentType": "Text", "content": body},
        "toRecipients": _recipients(msg["To"]),
    }
    cc = _recipients(msg["Cc"])
    if cc:
        message["ccRecipients"] = cc
    attachments = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True) or b""
        attachments.append({
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": part.get_filename() or "attachment",
            "contentType": part.get_content_type(),
            "contentBytes": base64.b64encode(payload).decode(),
        })
    if attachments:
        message["attachments"] = attachments
    return {"message": message, "saveToSentItems": True}


def _send_graph(account: Account, msg: EmailMessage) -> dict:
    payload = _graph_payload(msg)
    token = auth.access_token(account, resource="graph")
    resp = httpx.post(GRAPH_SENDMAIL_URL, json=payload, timeout=60,
                      headers={"Authorization": f"Bearer {token}"})
    if resp.status_code not in (200, 202):
        raise RuntimeError(
            f"Graph sendMail failed {resp.status_code}: {resp.text[:500]}")
    return {"ok": True, "from": account.name, "to": msg["To"],
            "subject": msg["Subject"], "via": "graph"}


def _clean_message_id(raw: str) -> str:
    # IMAP header values can carry folding whitespace (\r\n\t).
    return "".join((raw or "").split())


def resolve_graph_message(account: Account,
                          internet_message_id: str) -> dict:
    """Map an IMAP Message-ID to the Graph message (id + recipients).

    Needs the Mail.ReadBasic scope (metadata only). Until the user
    re-consents to it at login, the token mint fails with
    AADSTS65001; surface that as the exact fix instead of sending an
    unthreaded reply.
    """
    mid = _clean_message_id(internet_message_id)
    if not mid:
        raise RuntimeError("original message has no Message-ID header; "
                           "cannot resolve it in Graph for a threaded "
                           "reply")
    try:
        token = auth.access_token(account, resource="graph-read")
    except auth.AuthError as exc:
        raise RuntimeError(
            "Graph lookup for threaded reply needs the "
            "Mail.ReadBasic scope, not yet consented for "
            f"{account.name}. Re-run: tb-email auth login --account "
            f"{account.name} (consent screen adds Mail.ReadBasic), "
            f"then retry the reply. Mint error: {exc}") from exc
    filt = "internetMessageId eq '{}'".format(mid.replace("'", "''"))
    query = urllib.parse.urlencode({
        "$filter": filt,
        "$select": "id,internetMessageId,subject,conversationId,"
                   "from,toRecipients,ccRecipients"})
    resp = httpx.get(f"{GRAPH_MESSAGES_URL}?{query}", timeout=60,
                     headers={"Authorization": f"Bearer {token}"})
    if resp.status_code != 200:
        raise RuntimeError(
            f"Graph message lookup failed {resp.status_code}: "
            f"{resp.text[:500]}. If this is a consent/scope error, "
            f"re-run: tb-email auth login --account {account.name}")
    matches = resp.json().get("value") or []
    if not matches:
        raise RuntimeError(
            f"Graph found no message with internetMessageId {mid}; "
            "refusing to send an unthreaded reply")
    # Same Message-ID can exist in Inbox and Sent; reply to the copy
    # that was not sent by this account so recipients derive right.
    for match in matches:
        sender = ((match.get("from") or {}).get("emailAddress") or {}
                  ).get("address", "")
        if sender.lower() != account.name.lower():
            return match
    return matches[0]


def _attachment_payloads(paths: list[str] | None) -> list[dict]:
    out = []
    for path in paths or []:
        p = Path(path)
        ctype, _ = mimetypes.guess_type(p.name)
        out.append({
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": p.name,
            "contentType": ctype or "application/octet-stream",
            "contentBytes": base64.b64encode(p.read_bytes()).decode(),
        })
    return out


def _merged_cc(graph_msg: dict, extra_cc: str,
               reply_all: bool) -> tuple[list[dict], list[str]]:
    """Extra Cc is additive and deduped (email-mcp semantics).

    Graph reply/replyAll derive recipients from the original; when we
    override ccRecipients we must restate the full Cc set, so merge
    the original Cc (reply-all only) with the extras, dropping any
    address already in To or Cc.
    """
    def addrs(recipients) -> list[tuple[str, str]]:
        return [((r.get("emailAddress") or {}).get("name", ""),
                  (r.get("emailAddress") or {}).get("address", ""))
                for r in recipients or []]

    seen = {a.lower() for _, a in addrs(graph_msg.get("toRecipients"))}
    merged: list[dict] = []
    if reply_all:
        for name, addr in addrs(graph_msg.get("ccRecipients")):
            if addr and addr.lower() not in seen:
                seen.add(addr.lower())
                email = {"address": addr}
                if name:
                    email["name"] = name
                merged.append({"emailAddress": email})
    added: list[str] = []
    for name, addr in getaddresses([extra_cc or ""]):
        if not addr or addr.lower() in seen:
            continue
        seen.add(addr.lower())
        email = {"address": addr}
        if name:
            email["name"] = name
        merged.append({"emailAddress": email})
        added.append(addr)
    return merged, added


def reply_graph(account: Account, orig: dict, body: str, *,
                reply_all: bool = False, cc: str = "",
                attachments: list[str] | None = None) -> dict:
    """Threaded m365 reply via Graph reply/replyAll on the original.

    Equivalent of email-mcp's Outlook COM Reply()/ReplyAll():
    Exchange derives recipients, Re: subject, threading headers and
    the quoted original. Plain case sends {"comment": body}, which
    Graph prepends above the quote. Extra Cc or attachments force
    the message-override form (comment and message cannot combine),
    where the quote is appended manually.
    """
    graph_msg = resolve_graph_message(account, orig.get("message_id", ""))
    action = "replyAll" if reply_all else "reply"
    url = (f"{GRAPH_MESSAGES_URL}/"
           f"{urllib.parse.quote(graph_msg['id'], safe='')}/{action}")
    cc_recipients, cc_added = _merged_cc(graph_msg, cc, reply_all)
    if not cc.strip() and not attachments:
        payload: dict = {"comment": body}
    else:
        quote = ("\n\n-----Original Message-----\n"
                 f"From: {orig.get('from', '')}\n"
                 f"Sent: {orig.get('date', '')}\n"
                 f"To: {orig.get('to', '')}\n"
                 + (f"Cc: {orig['cc']}\n" if orig.get("cc") else "")
                 + f"Subject: {orig.get('subject', '')}\n\n"
                 + (orig.get("body") or ""))
        message: dict = {"body": {"contentType": "Text",
                                  "content": body + quote}}
        if cc.strip():
            message["ccRecipients"] = cc_recipients
        if attachments:
            message["attachments"] = _attachment_payloads(attachments)
        payload = {"message": message}
    token = auth.access_token(account, resource="graph")
    resp = httpx.post(url, json=payload, timeout=60,
                      headers={"Authorization": f"Bearer {token}"})
    if resp.status_code not in (200, 202):
        raise RuntimeError(
            f"Graph {action} failed {resp.status_code}: "
            f"{resp.text[:500]}")
    subject = orig.get("subject", "")
    if not subject.lower().startswith("re:"):
        subject = "Re: " + subject
    result = {"ok": True, "from": account.name, "to": orig.get("from", ""),
              "subject": subject, "via": f"graph-{action}",
              "graph_message_id": graph_msg["id"],
              "conversation_id": graph_msg.get("conversationId", ""),
              "sent_copy": "graph reply saves to Sent Items"}
    if cc.strip():
        result["cc_added"] = cc_added
    if attachments:
        result["attachments_added"] = [Path(p).name for p in attachments]
    return result


def _send_smtp(account: Account, msg: EmailMessage) -> dict:
    token = auth.access_token(account)
    auth_str = base64.b64encode(
        auth.xoauth2_string(account.name, token)).decode()
    with smtplib.SMTP(account.smtp_host, account.smtp_port, timeout=60) as s:
        s.ehlo()
        s.starttls()
        s.ehlo()
        code, resp = s.docmd("AUTH", "XOAUTH2 " + auth_str)
        if code != 235:
            raise RuntimeError(f"SMTP XOAUTH2 auth failed {code}: "
                               f"{resp!r}; SMTP.Send scope may be missing")
        refused = s.send_message(msg)
    if refused:
        raise RuntimeError(f"recipients refused: {refused}")
    return {"ok": True, "from": account.name, "to": msg["To"],
            "subject": msg["Subject"], "via": "smtp"}


def send_message(account: Account, msg: EmailMessage) -> dict:
    if account.provider == "gmail":
        return _send_smtp(account, msg)
    return _send_graph(account, msg)


def send(account: Account, **kw) -> dict:
    return send_message(account, build_message(account, **kw))
