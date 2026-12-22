"""Send: Microsoft Graph sendMail for m365, SMTP XOAUTH2 for Gmail.

Account required by callers, no default. DSU's tenant disables SMTP
client authentication (535 SmtpClientAuthentication is disabled), so
m365 sends must not use SMTP; Graph Mail.Send is the route there.
"""
from __future__ import annotations

import base64
import mimetypes
import smtplib
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path

import httpx

from . import auth
from .config import Account

GRAPH_SENDMAIL_URL = "https://graph.microsoft.com/v1.0/me/sendMail"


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
                "headers); threaded reply via Graph needs the original "
                "message's Graph id (/me/messages/{id}/reply), which "
                "the IMAP entry_id does not carry")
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
