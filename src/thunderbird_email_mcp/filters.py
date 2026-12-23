"""Mongo-style filter (email-mcp subset) -> IMAP SEARCH + client check.

Supported: $and/$or, fields from/to/subject/body with $contains,
unread/read booleans, has_attachments. Unknown operators raise, never
silently match everything.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone


def parse_received(value) -> datetime:
    """ISO date/datetime -> aware UTC datetime. Naive means UTC."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _imap_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def to_imap_search(flt: dict | None) -> list[str]:
    if not flt:
        return ["ALL"]
    terms: list[str] = []
    for key, val in flt.items():
        if key == "$and":
            for sub in val:
                terms += to_imap_search(sub)
        elif key == "$or":
            subs = [to_imap_search(s) for s in val]
            if len(subs) == 1:
                terms += subs[0]
            elif subs:
                expr = subs[-1]
                for s in reversed(subs[:-1]):
                    expr = ["OR"] + s + expr
                terms += expr
        elif key in ("from", "to", "subject", "body"):
            needle = val.get("$contains") if isinstance(val, dict) else val
            if needle is None:
                raise ValueError(f"unsupported filter for {key}: {val!r}")
            terms += [key.upper(), _imap_quote(str(needle))]
        elif key == "unread":
            terms.append("UNSEEN" if val else "SEEN")
        elif key == "read":
            terms.append("SEEN" if val else "UNSEEN")
        elif key in ("received_after", "received_before"):
            # SINCE/BEFORE are whole-day; search a day wide, then
            # matches_client filters exactly on INTERNALDATE.
            dt = parse_received(val.get("$gt") or val.get("$gte")
                                or val.get("$lt") or val.get("$lte")
                                if isinstance(val, dict) else val)
            if key == "received_after":
                terms += ["SINCE", (dt - timedelta(days=1))
                          .strftime("%d-%b-%Y")]
            else:
                terms += ["BEFORE", (dt + timedelta(days=1))
                          .strftime("%d-%b-%Y")]
        elif key == "has_attachments":
            pass  # client-side only; IMAP has no standard search key
        else:
            raise ValueError(f"unsupported filter field: {key}")
    return terms or ["ALL"]


def matches_client(flt: dict | None, msg: dict) -> bool:
    """Client-side check for fields IMAP search cannot express."""
    if not flt:
        return True
    for key, val in flt.items():
        if key == "$and":
            if not all(matches_client(s, msg) for s in val):
                return False
        elif key == "$or":
            if not any(matches_client(s, msg) for s in val):
                return False
        elif key in ("received_after", "received_before"):
            raw = msg.get("received")
            if not raw:
                return False
            when = parse_received(raw)
            bound = parse_received(val.get("$gt") or val.get("$gte")
                                   or val.get("$lt") or val.get("$lte")
                                   if isinstance(val, dict) else val)
            if key == "received_after" and not when > bound:
                return False
            if key == "received_before" and not when < bound:
                return False
        elif key == "has_attachments":
            if bool(msg.get("has_attachments")) != bool(val):
                return False
        elif key in ("from", "to", "subject"):
            needle = val.get("$contains") if isinstance(val, dict) else val
            if needle and str(needle).lower() not in \
                    str(msg.get(key, "")).lower():
                return False
    return True


def safe_filename(name: str) -> str:
    name = re.sub(r"[/\\:\x00-\x1f]", "_", name or "attachment")
    name = name.strip(". ") or "attachment"
    return name[:180]
