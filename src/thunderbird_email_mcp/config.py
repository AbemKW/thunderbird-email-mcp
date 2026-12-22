"""Config + account registry. Secrets live under TB_EMAIL_HOME (0700)."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

# Thunderbird's public OAuth client ID (Mozilla-registered). Using it
# outside Thunderbird is common in the mbsync/msmtp ecosystem but is
# impersonation-adjacent: the consent screen says "Thunderbird".
# Prefer your own Azure app registration: set TB_EMAIL_CLIENT_ID or
# per-account client_id. See docs/PLAN.md.
THUNDERBIRD_CLIENT_ID = "9e5f94bc-e8a4-4e73-b8be-63364c29d753"

PROVIDER_DEFAULTS = {
    "m365": {"imap_host": "outlook.office365.com", "imap_port": 993,
             "smtp_host": "smtp.office365.com", "smtp_port": 587},
    "gmail": {"imap_host": "imap.gmail.com", "imap_port": 993,
              "smtp_host": "smtp.gmail.com", "smtp_port": 587},
}


def config_dir() -> Path:
    return Path(os.environ.get("TB_EMAIL_HOME",
                               Path.home() / ".config" / "tb-email"))


def google_client_secrets_file() -> Path:
    """Own Google Cloud OAuth client (Fitbit-style). 0600, never in git."""
    return Path(os.environ.get(
        "TB_EMAIL_GOOGLE_CLIENT_SECRETS",
        config_dir() / "client_secret.json"))


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def write_private_json(path: Path, data) -> None:
    """Atomic write, 0600, never world-readable even briefly."""
    ensure_private_dir(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)


@dataclass
class Account:
    name: str                       # SMTP address; required on sends
    provider: str = "m365"          # m365 | gmail
    imap_host: str = ""
    imap_port: int = 993
    smtp_host: str = ""
    smtp_port: int = 587
    client_id: str = ""             # own Azure app registration, if any
    tenant: str = "common"

    def __post_init__(self):
        for k, v in PROVIDER_DEFAULTS.get(self.provider, {}).items():
            if not getattr(self, k):
                setattr(self, k, v)

    @property
    def token_file(self) -> Path:
        safe = self.name.replace("/", "_").replace("@", "_at_")
        return config_dir() / "tokens" / f"{safe}.json"

    @property
    def encrypted_token_file(self) -> Path:
        return self.token_file.with_suffix(".json.enc")

    def resolved_client_id(self) -> tuple[str, bool]:
        """(client_id, is_thunderbird_default). Env > account > default."""
        env = os.environ.get("TB_EMAIL_CLIENT_ID", "")
        if env:
            return env, env == THUNDERBIRD_CLIENT_ID
        if self.client_id:
            return self.client_id, self.client_id == THUNDERBIRD_CLIENT_ID
        return THUNDERBIRD_CLIENT_ID, True


def _registry_file() -> Path:
    return config_dir() / "accounts.json"


def load_accounts() -> list[Account]:
    f = _registry_file()
    if not f.exists():
        return []
    return [Account(**a) for a in json.loads(f.read_text())]


def save_account(account: Account) -> None:
    accounts = [a for a in load_accounts() if a.name != account.name]
    accounts.append(account)
    write_private_json(_registry_file(), [asdict(a) for a in accounts])


def find_account(name: str | None) -> Account:
    accounts = load_accounts()
    if not accounts:
        raise LookupError("no accounts configured; run: tb-email auth login "
                          "--account you@example.com")
    if not name:
        if len(accounts) == 1:
            return accounts[0]
        raise LookupError("account required; configured: "
                          + ", ".join(a.name for a in accounts))
    low = name.lower()
    for a in accounts:
        if a.name.lower() == low:
            return a
    matches = [a for a in accounts if low in a.name.lower()]
    if len(matches) == 1:
        return matches[0]
    raise LookupError(f"account {name!r} not found; configured: "
                      + ", ".join(a.name for a in accounts))
