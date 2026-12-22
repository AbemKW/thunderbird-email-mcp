import json
import os
import stat

import pytest

from thunderbird_email_mcp import auth, tools
from thunderbird_email_mcp.config import (Account, find_account,
                                         load_accounts, save_account,
                                         write_private_json)
from thunderbird_email_mcp.filters import (matches_client, safe_filename,
                                          to_imap_search)
from thunderbird_email_mcp.ids import decode_entry_id, encode_entry_id
from thunderbird_email_mcp.smtp_client import build_message


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_EMAIL_HOME", str(tmp_path / "tb"))
    monkeypatch.delenv("TB_EMAIL_CLIENT_ID", raising=False)


def test_entry_id_roundtrip():
    eid = encode_entry_id("a@dsu.edu", "INBOX", 42, 1234)
    assert decode_entry_id(eid) == {"account": "a@dsu.edu", "folder": "INBOX",
                                    "uid": 42, "uidvalidity": 1234}
    with pytest.raises(ValueError):
        decode_entry_id("not-an-id!!!")


def test_filter_to_imap():
    flt = {"$and": [{"from": {"$contains": "@kyros.com"}}, {"unread": True}]}
    assert to_imap_search(flt) == ["FROM", '"@kyros.com"', "UNSEEN"]
    assert to_imap_search(None) == ["ALL"]
    assert to_imap_search({"$or": [{"subject": "a"}, {"subject": "b"}]}) \
        == ["OR", "SUBJECT", '"a"', "SUBJECT", '"b"']
    with pytest.raises(ValueError):
        to_imap_search({"bogus": 1})


def test_filter_client_attachments():
    assert matches_client({"has_attachments": True},
                          {"has_attachments": True})
    assert not matches_client({"has_attachments": True},
                              {"has_attachments": False})


def test_safe_filename():
    assert safe_filename("../../etc/passwd") == "_.._etc_passwd"
    assert safe_filename("") == "attachment"


def test_token_store_0600(tmp_path):
    acct = Account(name="a@dsu.edu")
    auth._store(acct, {"refresh_token": "r", "access_token": "x",
                       "expires_in": 3600})
    mode = stat.S_IMODE(os.stat(acct.token_file).st_mode)
    assert mode == 0o600
    assert stat.S_IMODE(os.stat(acct.token_file.parent).st_mode) == 0o700
    assert auth.load_token(acct)["refresh_token"] == "r"


def test_access_token_cached_and_refresh(monkeypatch):
    acct = Account(name="a@dsu.edu")
    auth._store(acct, {"refresh_token": "r1", "access_token": "cached",
                       "expires_in": 3600})
    assert auth.access_token(acct) == "cached"
    monkeypatch.setattr(auth, "_post_token",
                        lambda url, data: {"refresh_token": "r2",
                                           "access_token": "fresh",
                                           "expires_in": 3600})
    assert auth.access_token(acct, force_refresh=True) == "fresh"
    assert auth.load_token(acct)["refresh_token"] == "r2"


def test_client_id_resolution(monkeypatch):
    acct = Account(name="a@dsu.edu")
    cid, is_default = acct.resolved_client_id()
    assert is_default and cid == "9e5f94bc-e8a4-4e73-b8be-63364c29d753"
    monkeypatch.setenv("TB_EMAIL_CLIENT_ID", "my-azure-app")
    assert acct.resolved_client_id() == ("my-azure-app", False)
    monkeypatch.delenv("TB_EMAIL_CLIENT_ID")
    acct2 = Account(name="b@dsu.edu", client_id="acct-app")
    assert acct2.resolved_client_id() == ("acct-app", False)


def test_account_registry_and_find():
    save_account(Account(name="Abem.Woldesenbet@trojans.dsu.edu"))
    save_account(Account(name="other@gmail.com", provider="gmail"))
    assert len(load_accounts()) == 2
    assert find_account("trojans").name.endswith("dsu.edu")
    with pytest.raises(LookupError):
        find_account(None)          # ambiguous: no silent default
    with pytest.raises(LookupError):
        find_account("nope@example.com")


def test_send_requires_account():
    with pytest.raises(ValueError):
        tools.send_email(to="x@y.z", subject="s", body="b", account="")


def test_build_message_threading_and_attachment(tmp_path):
    att = tmp_path / "note.txt"
    att.write_text("hi")
    acct = Account(name="a@dsu.edu")
    msg = build_message(acct, to="b@c.d", subject="Re: hi", body="body",
                        attachments=[str(att)], in_reply_to="<m1>",
                        references="<m0> <m1>")
    assert msg["In-Reply-To"] == "<m1>"
    assert [p.get_filename() for p in msg.iter_attachments()] == ["note.txt"]


def test_xoauth2_string():
    assert auth.xoauth2_string("a@b.c", "tok") == \
        b"user=a@b.c\x01auth=Bearer tok\x01\x01"


def test_calendar_stub_is_clear():
    with pytest.raises(NotImplementedError, match="Phase 3"):
        tools.list_calendar()


def test_private_json_atomic(tmp_path):
    p = tmp_path / "x" / "y.json"
    write_private_json(p, {"a": 1})
    assert json.loads(p.read_text()) == {"a": 1}
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
