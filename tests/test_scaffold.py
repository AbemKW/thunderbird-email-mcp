from thunderbird_email_mcp.tools import TOOLS

def test_tools_mirror_email_mcp():
    assert "query_emails" in TOOLS and "send_email" in TOOLS
    assert len(TOOLS) == 18  # 17 mirrored + sweep_emails
