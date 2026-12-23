import base64
import email

import pytest

from thunderbird_email_mcp import auth, smtp_client, tools
from thunderbird_email_mcp.config import Account

# 22-byte conversation prefix, base64 (Exchange Thread-Index shape).
THREAD_INDEX = base64.b64encode(bytes(range(22))).decode()

ORIG = {
    "from": '"Olson, Bryon" <Bryon.Olson@dsu.edu>',
    "to": '"Woldesenbet, Abem" <Abem.Woldesenbet@trojans.dsu.edu>',
    "cc": '"Millage, Steve" <Steve.Millage@dsu.edu>, '
          '"Behrens, Andy" <Andy.Behrens@dsu.edu>',
    "subject": "RE: Second GPU VM",
    "date": "Tue, 22 Dec 2026 16:56:27 -0600",
    "message_id": "\r\n\t<abc@dsu.edu>",
    "references": "<root@dsu.edu>",
    "thread_index": THREAD_INDEX,
    "thread_topic": "Second GPU VM",
    "body": "original text",
}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_EMAIL_HOME", str(tmp_path / "tb"))
    monkeypatch.delenv("TB_EMAIL_CLIENT_ID", raising=False)
    monkeypatch.setattr(
        auth, "access_token",
        lambda account, resource="default", force_refresh=False:
        f"tok-{resource}")


class Resp:
    def __init__(self, status_code=202, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


def mock_graph_post(monkeypatch, seen):
    def fake_post(url, timeout, headers, json=None, content=None):
        seen.update(url=url, headers=headers, json=json, content=content)
        return Resp(202)

    monkeypatch.setattr(smtp_client.httpx, "post", fake_post)


def test_m365_reply_all_sends_threaded_mime(monkeypatch):
    # No Graph lookup, no Mail.ReadBasic: threading rides in the MIME
    # under the already-consented Mail.Send.
    acct = Account(name="Abem.Woldesenbet@trojans.dsu.edu")
    monkeypatch.setattr(tools, "_require_account", lambda a: acct)
    monkeypatch.setattr(tools, "read_email", lambda eid, a=None: ORIG)
    seen = {}
    mock_graph_post(monkeypatch, seen)
    result = tools.reply_email("eid", "thanks", acct.name, reply_all=True)
    assert seen["url"].endswith("/me/sendMail")
    assert seen["headers"]["Authorization"] == "Bearer tok-graph"
    assert seen["headers"]["Content-Type"] == "text/plain"
    assert seen["json"] is None
    msg = email.message_from_bytes(base64.b64decode(seen["content"]))
    assert msg["In-Reply-To"] == "<abc@dsu.edu>"
    assert msg["References"] == "<root@dsu.edu> <abc@dsu.edu>"
    assert msg["Subject"] == "RE: Second GPU VM"
    assert msg["Thread-Topic"] == "Second GPU VM"
    child = base64.b64decode(msg["Thread-Index"])
    assert child[:22] == bytes(range(22)) and len(child) == 27
    assert "Bryon.Olson@dsu.edu" in msg["To"]
    assert "Steve.Millage@dsu.edu" in msg["Cc"]
    assert "Andy.Behrens@dsu.edu" in msg["Cc"]
    assert "Abem.Woldesenbet@trojans.dsu.edu" not in (
        msg["To"] + (msg["Cc"] or ""))
    body = msg.get_payload(decode=True).decode()
    assert body.startswith("thanks\n")
    assert "-----Original Message-----" in body
    assert result["via"] == "graph-mime"
    assert result["sent_copy"] == "graph saveToSentItems"


def test_m365_reply_extra_cc_merged_deduped(monkeypatch):
    acct = Account(name="Abem.Woldesenbet@trojans.dsu.edu")
    monkeypatch.setattr(tools, "_require_account", lambda a: acct)
    monkeypatch.setattr(tools, "read_email", lambda eid, a=None: ORIG)
    seen = {}
    mock_graph_post(monkeypatch, seen)
    tools.reply_email("eid", "hi", acct.name, reply_all=True,
                      cc="Andy.Behrens@dsu.edu, extra@dsu.edu")
    msg = email.message_from_bytes(base64.b64decode(seen["content"]))
    assert msg["Cc"].count("Andy.Behrens@dsu.edu") == 1
    assert "extra@dsu.edu" in msg["Cc"]


def test_no_readbasic_scope_anywhere():
    # Mail.ReadBasic at login hit DSU's admin-approval wall; the MIME
    # reply path must never request it again.
    assert not any("ReadBasic" in s for s in auth.M365_SCOPES)
    acct = Account(name="a@dsu.edu")
    assert auth._resource_scopes(acct, "graph") == [
        "https://graph.microsoft.com/Mail.Send", "offline_access"]
    with pytest.raises(auth.AuthError):
        auth._resource_scopes(acct, "graph-read")


def test_child_thread_index_rejects_garbage():
    assert smtp_client.child_thread_index("") == ""
    assert smtp_client.child_thread_index("not base64!!") == ""
    assert smtp_client.child_thread_index(
        base64.b64encode(b"short").decode()) == ""


def test_gmail_reply_headers_and_reply_all(monkeypatch):
    acct = Account(name="me@gmail.com", provider="gmail")
    orig = dict(ORIG, to="me@gmail.com, other@gmail.com",
                cc="cc@gmail.com")
    monkeypatch.setattr(tools, "_require_account", lambda a: acct)
    monkeypatch.setattr(tools, "read_email", lambda eid, a=None: orig)
    captured = {}

    def fake_send(account, msg):
        captured["msg"] = msg
        return {"ok": True, "via": "smtp"}

    monkeypatch.setattr(smtp_client, "send_message", fake_send)
    result = tools.reply_email("eid", "hello", acct.name, reply_all=True)
    msg = captured["msg"]
    assert msg["In-Reply-To"] == "<abc@dsu.edu>"
    assert msg["References"] == "<root@dsu.edu> <abc@dsu.edu>"
    assert msg["Subject"] == "RE: Second GPU VM"
    assert "other@gmail.com" in msg["To"]
    assert "me@gmail.com" not in msg["To"].split(",")[1]
    assert msg["Cc"] == "cc@gmail.com"
    body = msg.get_body(preferencelist=("plain",)).get_content()
    assert body.startswith("hello\n")
    assert "-----Original Message-----" in body
    assert "original text" in body
    assert result["in_reply_to"] == "\r\n\t<abc@dsu.edu>"
