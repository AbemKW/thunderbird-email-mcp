"""IMAP XOAUTH2 engine: query/read/drafts/mark/attachments."""
from __future__ import annotations

import email
import imaplib
import re
from email.header import decode_header
from email.message import Message
from pathlib import Path

from . import auth
from .config import Account
from .filters import matches_client, safe_filename, to_imap_search
from .ids import decode_entry_id, encode_entry_id

SPECIAL_USE = {"drafts": "\\Drafts", "sent": "\\Sent",
               "trash": "\\Trash", "junk": "\\Junk", "inbox": "\\Inbox",
               # Gmail labels via SPECIAL-USE (RFC 6154); names like
               # "[Gmail]/Sent Mail" are localized, never hardcode.
               "all": "\\All", "important": "\\Important",
               "starred": "\\Flagged", "flagged": "\\Flagged"}


def connect(account: Account) -> imaplib.IMAP4_SSL:
    token = auth.access_token(account)
    conn = imaplib.IMAP4_SSL(account.imap_host, account.imap_port)
    conn.authenticate("XOAUTH2",
                      lambda _: auth.xoauth2_string(account.name, token))
    return conn


def _decode(value: str | None) -> str:
    if not value:
        return ""
    parts = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", "replace"))
        else:
            parts.append(chunk)
    return "".join(parts)


def list_folders(conn) -> list[dict]:
    typ, data = conn.list()
    folders = []
    for line in data or []:
        text = line.decode() if isinstance(line, bytes) else line
        m = re.match(r'\(([^)]*)\)\s+"([^"]*)"\s+"?([^"]+)"?$', text)
        if m:
            flags, _delim, name = m.groups()
            folders.append({"name": name, "flags": flags.split()})
    return folders


def special_folder(conn, kind: str) -> str:
    """SPECIAL-USE lookup; never hardcode localized folder names."""
    flag = SPECIAL_USE[kind]
    for f in list_folders(conn):
        if flag in f["flags"]:
            return f["name"]
    fallbacks = {"inbox": "INBOX", "drafts": "Drafts", "sent": "Sent",
                 "trash": "Trash", "junk": "Junk", "all": "[Gmail]/All Mail",
                 "important": "[Gmail]/Important",
                 "starred": "[Gmail]/Starred", "flagged": "[Gmail]/Starred"}
    return fallbacks[kind]


def resolve_folder(conn, folder: str) -> str:
    """Alias (sent/drafts/all/starred/...) -> real SPECIAL-USE name."""
    kind = folder.strip().lower()
    if kind in SPECIAL_USE:
        return special_folder(conn, kind)
    return folder


def _uidvalidity(conn) -> int | None:
    typ, data = conn.response("UIDVALIDITY")
    if data and data[0]:
        try:
            return int(data[0])
        except (TypeError, ValueError):
            return None
    return None


def _summarize(account: Account, folder: str, uid: int,
               uidvalidity, msg: Message, flags: bytes) -> dict:
    has_att = any(p.get_content_disposition() == "attachment"
                  for p in msg.walk())
    return {
        "entry_id": encode_entry_id(account.name, folder, uid, uidvalidity),
        "account": account.name, "folder": folder, "uid": uid,
        "from": _decode(msg.get("From")), "to": _decode(msg.get("To")),
        "cc": _decode(msg.get("Cc")), "subject": _decode(msg.get("Subject")),
        "date": msg.get("Date", ""), "message_id": msg.get("Message-ID", ""),
        "unread": b"\\Seen" not in flags, "has_attachments": has_att,
    }


def query(account: Account, flt: dict | None = None, *, limit: int = 20,
          folder: str = "INBOX", order_by: str = "received_desc") -> list[dict]:
    conn = connect(account)
    try:
        folder = resolve_folder(conn, folder)
        conn.select(folder, readonly=True)
        validity = _uidvalidity(conn)
        typ, data = conn.uid("SEARCH", None, *to_imap_search(flt))
        uids = [int(u) for u in (data[0].split() if data and data[0] else [])]
        uids.sort(reverse=(order_by != "received_asc"))
        out = []
        for uid in uids:
            if len(out) >= limit:
                break
            typ, fetched = conn.uid(
                "FETCH", str(uid),
                "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE "
                "MESSAGE-ID CONTENT-TYPE)])")
            raw, flags = _fetch_parts(fetched)
            if raw is None:
                continue
            msg = email.message_from_bytes(raw)
            summary = _summarize(account, folder, uid, validity, msg, flags)
            # has_attachments from headers alone is unreliable; only
            # client-filter when the filter asks and type says multipart
            if flt and _needs_attachment_check(flt):
                summary["has_attachments"] = \
                    "multipart/mixed" in (msg.get("Content-Type") or "")
            if matches_client(flt, summary):
                out.append(summary)
        return out
    finally:
        _logout(conn)


def _needs_attachment_check(flt: dict) -> bool:
    if "has_attachments" in flt:
        return True
    return any(_needs_attachment_check(s)
               for k in ("$and", "$or") for s in flt.get(k, []))


def _fetch_parts(fetched) -> tuple[bytes | None, bytes]:
    raw, flags = None, b""
    for item in fetched or []:
        if isinstance(item, tuple):
            meta, raw = item[0], item[1]
            flags = meta if isinstance(meta, bytes) else b""
    return raw, flags


def _select_for_entry(conn, entry: dict) -> None:
    conn.select(entry["folder"])
    validity = _uidvalidity(conn)
    if entry["uidvalidity"] is not None and validity is not None \
            and int(entry["uidvalidity"]) != validity:
        raise ValueError("entry_id stale: mailbox UIDVALIDITY changed; "
                         "re-run query_emails for fresh ids")


def _fetch_message(conn, uid: int) -> tuple[Message, bytes]:
    typ, fetched = conn.uid("FETCH", str(uid), "(FLAGS BODY.PEEK[])")
    raw, flags = _fetch_parts(fetched)
    if raw is None:
        raise LookupError(f"message uid {uid} not found")
    return email.message_from_bytes(raw), flags


def body_text(msg: Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" \
                    and part.get_content_disposition() != "attachment":
                payload = part.get_payload(decode=True) or b""
                return payload.decode(part.get_content_charset() or "utf-8",
                                      "replace")
        return ""
    payload = msg.get_payload(decode=True) or b""
    return payload.decode(msg.get_content_charset() or "utf-8", "replace")


def read(account: Account, entry_id: str) -> dict:
    entry = decode_entry_id(entry_id)
    conn = connect(account)
    try:
        _select_for_entry(conn, entry)
        msg, flags = _fetch_message(conn, entry["uid"])
        out = _summarize(account, entry["folder"], entry["uid"],
                         entry["uidvalidity"], msg, flags)
        out["body"] = body_text(msg)
        out["attachments"] = [
            {"filename": safe_filename(_decode(p.get_filename())),
             "content_type": p.get_content_type()}
            for p in msg.walk()
            if p.get_content_disposition() == "attachment"]
        out["in_reply_to"] = msg.get("In-Reply-To", "")
        out["references"] = msg.get("References", "")
        # Exchange threading headers; a reply extends Thread-Index so
        # Outlook groups it even where References alone would not.
        out["thread_index"] = "".join(
            (msg.get("Thread-Index") or "").split())
        out["thread_topic"] = _decode(msg.get("Thread-Topic"))
        return out
    finally:
        _logout(conn)


def mark_as_read(account: Account, entry_id: str, read: bool = True) -> dict:
    entry = decode_entry_id(entry_id)
    conn = connect(account)
    try:
        _select_for_entry(conn, entry)
        conn.uid("STORE", str(entry["uid"]),
                 "+FLAGS" if read else "-FLAGS", "(\\Seen)")
        return {"ok": True, "entry_id": entry_id, "read": read}
    finally:
        _logout(conn)


def append_message(account: Account, folder_kind: str, raw: bytes,
                   flags: str = "") -> dict:
    conn = connect(account)
    try:
        folder = special_folder(conn, folder_kind)
        typ, data = conn.append(folder, flags or None, None, raw)
        if typ != "OK":
            raise RuntimeError(f"APPEND to {folder} failed: {data}")
        return {"ok": True, "folder": folder}
    finally:
        _logout(conn)


def delete_message(account: Account, entry_id: str) -> dict:
    """Move to Trash (COPY + delete + expunge), like email-mcp."""
    entry = decode_entry_id(entry_id)
    conn = connect(account)
    try:
        trash = special_folder(conn, "trash")
        _select_for_entry(conn, entry)
        if entry["folder"] != trash:
            conn.uid("COPY", str(entry["uid"]), trash)
        conn.uid("STORE", str(entry["uid"]), "+FLAGS", "(\\Deleted)")
        conn.expunge()
        return {"ok": True, "moved_to": trash}
    finally:
        _logout(conn)


def list_drafts(account: Account, limit: int = 20) -> list[dict]:
    conn = connect(account)
    try:
        folder = special_folder(conn, "drafts")
    finally:
        _logout(conn)
    return query(account, None, limit=limit, folder=folder)


def download_attachments(account: Account, entry_id: str,
                         out_dir: str | Path) -> dict:
    entry = decode_entry_id(entry_id)
    conn = connect(account)
    try:
        _select_for_entry(conn, entry)
        msg, _ = _fetch_message(conn, entry["uid"])
        dest = Path(out_dir)
        dest.mkdir(parents=True, exist_ok=True)
        saved = []
        for part in msg.walk():
            if part.get_content_disposition() != "attachment":
                continue
            name = safe_filename(_decode(part.get_filename()))
            path = dest / name
            if dest.resolve() not in path.resolve().parents \
                    and path.resolve().parent != dest.resolve():
                raise ValueError(f"unsafe attachment name: {name}")
            path.write_bytes(part.get_payload(decode=True) or b"")
            saved.append(str(path))
        return {"ok": True, "saved": saved}
    finally:
        _logout(conn)


def _logout(conn) -> None:
    try:
        conn.logout()
    except Exception:
        pass
