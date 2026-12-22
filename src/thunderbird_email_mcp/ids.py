"""Opaque entry_id: base64url JSON {account, folder, uid, uidvalidity}.
Replaces Outlook EntryID. UIDVALIDITY is checked on read so a mailbox
rebuild errors clearly instead of returning the wrong mail."""
from __future__ import annotations

import base64
import json


def encode_entry_id(account: str, folder: str, uid: int,
                    uidvalidity: int | None) -> str:
    raw = json.dumps({"a": account, "f": folder, "u": int(uid),
                      "v": uidvalidity}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_entry_id(entry_id: str) -> dict:
    pad = "=" * (-len(entry_id) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(entry_id + pad))
        return {"account": data["a"], "folder": data["f"],
                "uid": int(data["u"]), "uidvalidity": data.get("v")}
    except Exception as exc:
        raise ValueError(f"invalid entry_id: {entry_id!r}") from exc
