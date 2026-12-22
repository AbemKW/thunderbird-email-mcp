import urllib.parse

import pytest

from thunderbird_email_mcp import auth, smtp_client, tools
from thunderbird_email_mcp.config import Account

ORIG = {
    "from": '"Olson, Bryon" <Bryon.Olson@dsu.edu>',
    "to": '"Woldesenbet, Abem" <Abem.Woldesenbet@trojans.dsu.edu>',
    "cc": '"Millage, Steve" <Steve.Millage@dsu.edu>, '
          '"Behrens, Andy" <Andy.Behrens@dsu.edu>',
    "subject": "RE: Second GPU VM",
    "date": "Tue, 22 Dec 2026 16:56:27 -0600",
    "message_id": "\r\n\t<abc@dsu.edu>",
    "references": "<root@dsu.edu>",
    "body": "original text",
}

GRAPH_MSG = {
    "id": "AAMkAGraphId==",
    "internetMessageId": "<abc@dsu.edu>",
    "subject": "RE: Second GPU VM",
    "conversationId": "conv-1",
    "from": {"emailAddress": {"name": "Olson, Bryon",
                              "address": "Bryon.Olson@dsu.edu"}},
    "toRecipients": [{"emailAddress": {
        "address": "Abem.Woldesenbet@trojans.dsu.edu"}}],
    "ccRecipients": [
        {"emailAddress": {"name": "Millage, Steve",
                          "address": "Steve.Millage@dsu.edu"}},
        {"emailAddress": {"name": "Behrens, Andy",
                          "address": "Andy.Behrens@dsu.edu"}}],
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


def mock_graph(monkeypatch, seen, lookup=None):
    def fake_get(url, timeout, headers):
        seen["lookup_url"] = url
        seen["lookup_auth"] = headers["Authorization"]
        return lookup or Resp(200, {"value": [GRAPH_MSG]})

    def fake_post(url, json, timeout, headers):
        seen["post_url"] = url
        seen["post_json"] = json
        seen["post_auth"] = headers["Authorization"]
        return Resp(202)

    monkeypatch.setattr(smtp_client.httpx, "get", fake_get)
    monkeypatch.setattr(smtp_client.httpx, "post", fake_post)


def test_graph_reply_all_comment_threaded(monkeypatch):
    seen = {}
    mock_graph(monkeypatch, seen)
    acct = Account(name="Abem.Woldesenbet@trojans.dsu.edu")
    result = smtp_client.reply_graph(acct, ORIG, "thanks",
                                     reply_all=True)
    # Lookup filters on cleaned Message-ID, read token audience.
    q = urllib.parse.parse_qs(
        urllib.parse.urlparse(seen["lookup_url"]).query)
    assert q["$filter"] == ["internetMessageId eq '<abc@dsu.edu>'"]
    assert seen["lookup_auth"] == "Bearer tok-graph-read"
    # ReplyAll on the Graph id, comment form (quote auto), send token.
    assert seen["post_url"].endswith("/AAMkAGraphId%3D%3D/replyAll")
    assert seen["post_json"] == {"comment": "thanks"}
    assert seen["post_auth"] == "Bearer tok-graph"
    assert result["via"] == "graph-replyAll"
    assert result["subject"] == "RE: Second GPU VM"
    assert result["conversation_id"] == "conv-1"


def test_graph_reply_extra_cc_merged_deduped(monkeypatch):
    seen = {}
    mock_graph(monkeypatch, seen)
    acct = Account(name="Abem.Woldesenbet@trojans.dsu.edu")
    result = smtp_client.reply_graph(
        acct, ORIG, "hi", reply_all=True,
        cc="Andy.Behrens@dsu.edu, extra@dsu.edu")
    message = seen["post_json"]["message"]
    cc = [r["emailAddress"]["address"] for r in message["ccRecipients"]]
    assert cc == ["Steve.Millage@dsu.edu", "Andy.Behrens@dsu.edu",
                  "extra@dsu.edu"]
    assert result["cc_added"] == ["extra@dsu.edu"]
    assert "-----Original Message-----" in message["body"]["content"]
    assert message["body"]["content"].startswith("hi\n")


def test_graph_lookup_no_match_refuses_unthreaded(monkeypatch):
    seen = {}
    mock_graph(monkeypatch, seen, lookup=Resp(200, {"value": []}))
    acct = Account(name="a@dsu.edu")
    with pytest.raises(RuntimeError, match="refusing to send"):
        smtp_client.reply_graph(acct, ORIG, "hi", reply_all=True)


def test_graph_lookup_unconsented_scope_gives_relogin(monkeypatch):
    def boom(account, resource="default", force_refresh=False):
        raise auth.AuthError("AADSTS65001 not consented")

    monkeypatch.setattr(auth, "access_token", boom)
    acct = Account(name="a@dsu.edu")
    with pytest.raises(RuntimeError, match="Mail.ReadBasic.*auth login"):
        smtp_client.reply_graph(acct, ORIG, "hi")


def test_graph_read_scope_separate_from_send(monkeypatch):
    # Until re-consent, send mint must not request Mail.ReadBasic.
    assert "https://graph.microsoft.com/Mail.ReadBasic" \
        in auth.M365_SCOPES
    acct = Account(name="a@dsu.edu")
    assert auth._resource_scopes(acct, "graph") == [
        "https://graph.microsoft.com/Mail.Send", "offline_access"]
    assert auth._resource_scopes(acct, "graph-read") == [
        "https://graph.microsoft.com/Mail.ReadBasic", "offline_access"]


def test_tools_reply_m365_uses_graph(monkeypatch):
    acct = Account(name="Abem.Woldesenbet@trojans.dsu.edu")
    monkeypatch.setattr(tools, "_require_account", lambda a: acct)
    monkeypatch.setattr(tools, "read_email", lambda eid, a=None: ORIG)
    seen = {}
    monkeypatch.setattr(
        smtp_client, "reply_graph",
        lambda account, orig, body, **kw: seen.update(kw) or {"ok": True})
    assert tools.reply_email("eid", "body", acct.name,
                             reply_all=True) == {"ok": True}
    assert seen == {"reply_all": True, "cc": "", "attachments": None}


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
