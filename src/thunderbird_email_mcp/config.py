from dataclasses import dataclass
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "tb-email"

@dataclass
class Account:
    name: str            # SMTP address, required on sends
    provider: str        # "m365" | "gmail" | "imap"
    imap_host: str
    smtp_host: str
    token_file: Path     # refresh token, 0600, never logged
