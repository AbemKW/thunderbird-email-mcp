"""OAuth2 sign-in (auth-code+PKCE localhost, or device code) + refresh.

Microsoft identity platform v2 endpoints. The Phase 0 DSU consent test
is exactly `tb-email auth login --account <dsu-address>`: if the tenant
shows an admin-approval screen, stop -- do not request consent.
Tokens are stored 0600 and never logged.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import stat
import sys
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
from cryptography.fernet import Fernet, InvalidToken

from .config import (Account, config_dir, ensure_private_dir,
                     google_client_secrets_file, write_private_json)

# IMAP (outlook.office.com) and Graph sendMail (graph.microsoft.com)
# are separate token audiences: one consent at login, then the refresh
# token mints a per-resource access token. SMTP.Send stays requested
# for tenants where SMTP AUTH still works, but DSU disables it, so
# m365 sends go through Graph (see smtp_client.send_message).
M365_OUTLOOK_SCOPES = ["https://outlook.office.com/IMAP.AccessAsUser.All",
                       "https://outlook.office.com/SMTP.Send"]
# Mail.ReadBasic is only for resolving an IMAP Message-ID to the Graph
# message id before a threaded reply/replyAll (list messages, metadata
# only). It is minted as its own resource ("graph-read") so that, until
# the user re-consents to it, plain sendMail (Mail.Send only) keeps
# working instead of every Graph mint failing on the unconsented scope.
M365_GRAPH_SCOPES = ["https://graph.microsoft.com/Mail.Send",
                     "https://graph.microsoft.com/Mail.ReadBasic"]
M365_SCOPES = M365_OUTLOOK_SCOPES + M365_GRAPH_SCOPES + ["offline_access"]
GMAIL_SCOPES = ["https://mail.google.com/"]
# Gmail uses your OWN Google Cloud OAuth client (Fitbit-style):
# client_secret.json at TB_EMAIL_GOOGLE_CLIENT_SECRETS or
# ~/.config/tb-email/client_secret.json, mode 0600. No borrowed
# Thunderbird Google client. See docs/GMAIL.md.
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"


class AuthError(RuntimeError):
    pass


def load_google_client(path: Path | None = None) -> tuple[str, str]:
    """(client_id, client_secret) from client_secret.json (0600)."""
    f = path or google_client_secrets_file()
    if not f.exists():
        raise AuthError(
            f"Google client secrets not found at {f}. Create your own "
            "OAuth client in Google Cloud Console (Desktop app), download "
            "client_secret.json there, chmod 600. See docs/GMAIL.md.")
    if stat.S_IMODE(os.stat(f).st_mode) & 0o077:
        os.chmod(f, 0o600)
    try:
        data = json.loads(f.read_text())
    except (OSError, ValueError) as exc:
        raise AuthError(f"cannot read {f}: {exc}") from exc
    inner = data.get("installed") or data.get("web") or data
    cid, secret = inner.get("client_id", ""), inner.get("client_secret", "")
    if not cid or not secret:
        raise AuthError(f"{f} lacks client_id/client_secret; download the "
                        "Desktop-app client_secret.json from Google Cloud")
    return cid, secret


def _fernet() -> Fernet:
    """Token encryption key: TB_EMAIL_TOKEN_KEY env or token.key (0600)."""
    env = os.environ.get("TB_EMAIL_TOKEN_KEY", "")
    if env:
        return Fernet(env.encode())
    key_file = config_dir() / "token.key"
    ensure_private_dir(key_file.parent)
    if not key_file.exists():
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(Fernet.generate_key())
    os.chmod(key_file, 0o600)
    return Fernet(key_file.read_bytes().strip())


def _write_encrypted(path: Path, record: dict) -> None:
    ensure_private_dir(path.parent)
    blob = _fernet().encrypt(json.dumps(record).encode())
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(blob)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)


def _warn_if_thunderbird(account: Account) -> str:
    if account.provider == "gmail":
        return load_google_client()[0]
    client_id, is_default = account.resolved_client_id()
    if is_default:
        print("WARNING: using Thunderbird's public OAuth client ID. The "
              "consent screen will say Thunderbird. For an honest app "
              "identity register your own Azure app and set "
              "TB_EMAIL_CLIENT_ID. See docs/PLAN.md.", file=sys.stderr)
    return client_id


def _endpoints(account: Account) -> tuple[str, str, str, list[str]]:
    if account.provider == "gmail":
        return GOOGLE_AUTH, GOOGLE_TOKEN, "", GMAIL_SCOPES
    base = f"https://login.microsoftonline.com/{account.tenant}/oauth2/v2.0"
    return f"{base}/authorize", f"{base}/token", f"{base}/devicecode", M365_SCOPES


def _store(account: Account, token: dict, resource: str = "default") -> dict:
    """Persist tokens, caching access tokens per resource audience.

    The legacy access_token/expires_at fields mirror the "default"
    (IMAP/Gmail) token so older records and readers keep working;
    other resources (e.g. "graph") live only under access_tokens.
    A refresh for one resource must not evict another's cached token,
    but the rotated refresh_token always replaces the stored one.
    """
    if "refresh_token" not in token:
        raise AuthError("no refresh_token returned; offline_access scope "
                        "may have been denied. Re-run login.")
    try:
        record = load_token(account)
    except AuthError:
        record = {}
    expires_at = time.time() + int(token.get("expires_in", 3600))
    cache = dict(record.get("access_tokens") or {})
    if record.get("access_token") and "default" not in cache:
        cache["default"] = {"access_token": record["access_token"],
                            "expires_at": record.get("expires_at", 0),
                            "scope": record.get("scope", "")}
    cache[resource] = {"access_token": token.get("access_token", ""),
                       "expires_at": expires_at,
                       "scope": token.get("scope", "")}
    record.update({"account": account.name, "provider": account.provider,
                   "refresh_token": token["refresh_token"],
                   "access_tokens": cache})
    if resource == "default":
        record.update({"access_token": token.get("access_token", ""),
                       "expires_at": expires_at,
                       "scope": token.get("scope", "")})
    if account.provider == "gmail":
        _write_encrypted(account.encrypted_token_file, record)
    else:
        write_private_json(account.token_file, record)
    return record


def _store_login(account: Account, token: dict) -> dict:
    # Login consents to both m365 audiences at once, so the returned
    # access token's audience is ambiguous; drop it and let the first
    # access_token() call mint the right one from the refresh token.
    if account.provider != "gmail":
        token = {**token, "access_token": "", "expires_in": 0}
    return _store(account, token)


def load_token(account: Account) -> dict:
    enc = account.encrypted_token_file
    if enc.exists():
        try:
            return json.loads(_fernet().decrypt(enc.read_bytes()))
        except InvalidToken as exc:
            raise AuthError(
                f"cannot decrypt token for {account.name}; token.key "
                "changed or corrupt. Re-auth: tb-email auth login "
                f"--account {account.name} --provider gmail") from exc
    if not account.token_file.exists():
        raise AuthError(f"not signed in for {account.name}; run: "
                        f"tb-email auth login --account {account.name}"
                        + (" --provider gmail"
                           if account.provider == "gmail" else ""))
    return json.loads(account.token_file.read_text())


def _post_token(url: str, data: dict) -> dict:
    resp = httpx.post(url, data=data, timeout=30)
    body = resp.json()
    if resp.status_code != 200:
        desc = body.get("error_description") or body.get("error") or resp.text
        raise AuthError(f"token endpoint {resp.status_code}: {desc}")
    return body


def _resource_scopes(account: Account, resource: str) -> list[str]:
    if account.provider == "gmail":
        if resource != "default":
            raise AuthError(f"gmail has no {resource!r} token resource")
        return GMAIL_SCOPES
    if resource == "graph":
        return ["https://graph.microsoft.com/Mail.Send", "offline_access"]
    if resource == "graph-read":
        return ["https://graph.microsoft.com/Mail.ReadBasic",
                "offline_access"]
    if resource == "default":
        return M365_OUTLOOK_SCOPES + ["offline_access"]
    raise AuthError(f"unknown token resource {resource!r}")


def access_token(account: Account, *, force_refresh: bool = False,
                 resource: str = "default") -> str:
    """Access token for one audience ("default" IMAP/Gmail, "graph").

    Refresh requests only that resource's scopes: Microsoft rejects a
    token request mixing outlook.office.com and graph.microsoft.com
    scopes, and a token minted for one audience is useless at the other.
    """
    scopes = _resource_scopes(account, resource)
    record = load_token(account)
    cached = (record.get("access_tokens") or {}).get(resource) or {}
    if not cached and resource == "default":
        cached = {"access_token": record.get("access_token", ""),
                  "expires_at": record.get("expires_at", 0)}
    if not force_refresh and cached.get("access_token") \
            and cached.get("expires_at", 0) > time.time() + 60:
        return cached["access_token"]
    client_id = _warn_if_thunderbird(account)
    _, token_url, _, _ = _endpoints(account)
    data = {"client_id": client_id, "grant_type": "refresh_token",
            "refresh_token": record["refresh_token"],
            "scope": " ".join(scopes)}
    secret = _client_secret(account)
    if secret:
        data["client_secret"] = secret
    try:
        token = _post_token(token_url, data)
    except AuthError as exc:
        raise AuthError(f"refresh failed for {account.name} ({exc}). "
                        "Re-auth is one command: tb-email auth login "
                        f"--account {account.name}") from exc
    if "refresh_token" not in token:      # Google may not rotate
        token["refresh_token"] = record["refresh_token"]
    _store(account, token, resource=resource)
    return token.get("access_token", "")


def _client_secret(account: Account) -> str:
    if account.provider == "gmail":
        return load_google_client()[1]
    return os.environ.get("TB_EMAIL_CLIENT_SECRET", "")


def login_device_code(account: Account) -> dict:
    """Device-code flow: print URL+code, poll. Note: Microsoft is
    rolling out Conditional Access blocks on device code; if the tenant
    blocks it, use auth-code flow instead."""
    client_id = _warn_if_thunderbird(account)
    _, token_url, device_url, scopes = _endpoints(account)
    if not device_url:
        raise AuthError("device-code flow is Microsoft-only; use auth-code")
    resp = httpx.post(device_url, data={"client_id": client_id,
                                        "scope": " ".join(scopes)},
                      timeout=30)
    if resp.status_code != 200:
        raise AuthError(f"devicecode {resp.status_code}: {resp.text}")
    dev = resp.json()
    print(dev.get("message") or
          f"Open {dev['verification_uri']} and enter {dev['user_code']}")
    interval = int(dev.get("interval", 5))
    deadline = time.time() + int(dev.get("expires_in", 900))
    while time.time() < deadline:
        time.sleep(interval)
        resp = httpx.post(token_url, data={
            "client_id": client_id,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": dev["device_code"]}, timeout=30)
        body = resp.json()
        if resp.status_code == 200:
            return _store_login(account, body)
        err = body.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        raise AuthError(f"device-code sign-in failed: "
                        f"{body.get('error_description') or err}. If this "
                        "mentions admin approval, that is the Phase 0 "
                        "consent wall: stop, do not request consent.")
    raise AuthError("device-code sign-in timed out; re-run login")


def login_auth_code(account: Account, *, port: int = 8765,
                    open_browser: bool = True) -> dict:
    """Auth-code + PKCE with localhost redirect (Thunderbird-style)."""
    client_id = _warn_if_thunderbird(account)
    auth_url, token_url, _, scopes = _endpoints(account)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    redirect = f"http://localhost:{port}/"
    params = {"client_id": client_id, "response_type": "code",
              "redirect_uri": redirect, "response_mode": "query",
              "scope": " ".join(scopes), "state": state,
              "code_challenge": challenge, "code_challenge_method": "S256",
              "login_hint": account.name}
    if account.provider == "gmail":
        params["access_type"] = "offline"
        params["prompt"] = "consent"
    url = auth_url + "?" + urllib.parse.urlencode(params)
    print(f"Open this URL to sign in as {account.name}:\n{url}")
    print("If an admin-approval screen appears, that is the Phase 0 "
          "consent wall: stop, do not request consent.")
    if open_browser:
        webbrowser.open(url)

    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h1>Sign-in received. Close this tab.</h1>")

        def log_message(self, *a):  # silence
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    server.timeout = 600
    server.handle_request()
    server.server_close()
    if result.get("state") != state:
        raise AuthError("state mismatch; possible CSRF, aborting login")
    if "code" not in result:
        raise AuthError(f"sign-in failed: "
                        f"{result.get('error_description') or result}")
    data = {"client_id": client_id, "grant_type": "authorization_code",
            "code": result["code"], "redirect_uri": redirect,
            "code_verifier": verifier, "scope": " ".join(scopes)}
    secret = _client_secret(account)
    if secret:
        data["client_secret"] = secret
    return _store_login(account, _post_token(token_url, data))


def parse_pasteback(pasted: str, expected_state: str) -> str:
    """Extract auth code from a pasted redirect URL or bare code."""
    pasted = pasted.strip()
    if "://" in pasted or "code=" in pasted:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query)
        if q.get("state", [""])[0] not in ("", expected_state):
            raise AuthError("state mismatch; possible CSRF, aborting login")
        if "error" in q:
            raise AuthError(f"sign-in failed: {q['error'][0]}")
        code = q.get("code", [""])[0]
        if not code:
            raise AuthError("no code= in pasted URL; paste the full "
                            "redirect URL from the browser address bar")
        return code
    if not pasted:
        raise AuthError("nothing pasted; re-run login")
    return pasted


def login_gmail_pasteback(account: Account, *,
                          input_fn=input) -> dict:
    """Fitbit-style paste-back: works headless/on a VPS over SSH.

    Prints a Google sign-in URL; Abem signs in on any device, browser
    redirects to localhost (unreachable, expected), he pastes that
    full redirect URL back here. Refresh token stored encrypted.
    """
    client_id, secret = load_google_client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    redirect = "http://localhost:8765/"
    params = {"client_id": client_id, "response_type": "code",
              "redirect_uri": redirect, "scope": " ".join(GMAIL_SCOPES),
              "state": state, "code_challenge": challenge,
              "code_challenge_method": "S256",
              "login_hint": account.name,
              "access_type": "offline", "prompt": "consent"}
    url = GOOGLE_AUTH + "?" + urllib.parse.urlencode(params)
    print(f"Open this URL and sign in as {account.name}:\n{url}\n"
          "The browser will land on an unreachable localhost page; "
          "that is expected. Copy the FULL address-bar URL.")
    pasted = input_fn("Paste the redirect URL (or code) here: ")
    code = parse_pasteback(pasted, state)
    return _store(account, _post_token(GOOGLE_TOKEN, {
        "client_id": client_id, "client_secret": secret,
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": redirect, "code_verifier": verifier}))


def login(account: Account, *, flow: str = "auth-code") -> dict:
    if account.provider == "gmail":
        if flow == "device-code":
            raise AuthError("device-code is Microsoft-only; Gmail uses "
                            "paste-back (default flow)")
        return login_gmail_pasteback(account)
    if flow == "device-code":
        return login_device_code(account)
    return login_auth_code(account)


def xoauth2_string(user: str, token: str) -> bytes:
    return f"user={user}\x01auth=Bearer {token}\x01\x01".encode()
