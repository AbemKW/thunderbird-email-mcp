"""OAuth2 auth-code/PKCE + refresh. Phase 1. Token file 0600."""
# Thunderbird public client ID; see docs/PLAN.md impersonation note.
M365_CLIENT_ID = "9e5f94bc-e8a4-4e73-b8be-63364c29d753"
M365_SCOPES = ["https://outlook.office.com/IMAP.AccessAsUser.All",
               "https://outlook.office.com/SMTP.Send", "offline_access"]

def login(account: str) -> None:
    raise NotImplementedError("Phase 0 consent test first")

def access_token(account: str) -> str:
    raise NotImplementedError
