"""Zoho MCP: per-account server URL pasted by the admin, discovered OAuth, wildcard egress, no API key stored in the URL."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from duckclaw.admin_mcp_connectors import resolve_connector_bearer_token, validate_connector_egress
from duckclaw.mcp_connector_presets import preset_payload, preset_uses_mcp_dcr
from duckclaw.write_handlers.mcp_connectors import _validate_user_endpoint

OAUTH_URL = "https://duckclaw-60012345.zohomcp.com/mcp/message"


def test_zoho_preset_has_no_fixed_url_and_uses_discovered_oauth() -> None:
    p = preset_payload("zoho")
    assert p and p["transport"] == "streamable_http" and not p["endpoint_url"]
    assert p["metadata"]["endpoint_from_user"] is True and preset_uses_mcp_dcr("zoho")
    assert p["egress_hosts"] == ["*.zohomcp.com"]


@pytest.mark.parametrize(
    "url, ok",
    [
        (OAUTH_URL, True),
        ("https://zohomcp.com/mcp/message", False),          # bare domain: not a subdomain
        ("https://evilzohomcp.com/mcp/message", False),      # lookalike
        ("https://x.zohomcp.com.evil.io/mcp/message", False),
    ],
)
def test_wildcard_egress_matches_subdomains_only(url: str, ok: bool) -> None:
    c = {"transport": "streamable_http", "endpoint_url": url, "egress_hosts": ["*.zohomcp.com"]}
    if ok:
        validate_connector_egress(c)
    else:
        with pytest.raises(ValueError, match="egress host not allowed"):
            validate_connector_egress(c)


@pytest.mark.parametrize(
    "url, error",
    [
        (OAUTH_URL, None),
        ("", "https"),
        ("http://duckclaw-1.zohomcp.com/mcp/message", "https"),
        ("https://duckclaw-1.zohomcp.com/mcp/0a1b2c3d4e/message", "clave"),
        ("https://duckclaw-1.zohomcp.com/mcp/message?key=0a1b2c3d4e", "clave"),
    ],
)
def test_user_endpoint_must_be_https_and_keyless(url: str, error: str | None) -> None:
    c = {"transport": "streamable_http", "endpoint_url": url, "display_name": "Zoho"}
    if error is None:
        _validate_user_endpoint(c, preset_payload("zoho"))
    else:
        with pytest.raises(ValueError, match=error):
            _validate_user_endpoint(c, preset_payload("zoho"))


@pytest.mark.parametrize(
    "tool, allowed",
    [
        ("ZohoSprints_GetItems", True),
        ("ZohoDesk_getTickets", True),
        ("ZohoCliq_list_channels", True),
        ("ZohoDesk_searchTickets", True),
        ("ZohoDesk_createTicket", False),
        ("ZohoDesk_updateTicket", False),
        ("ZohoCliq_post_message", False),
        ("ZohoCliq_send_message", False),
        ("ZohoSprints_AddItem", False),
        ("ZohoSprints_DeleteSprint", False),
        ("ZohoDesk_SettingsGet", True),   # "Set" is not a whole word here
        ("ZohoCliq_StarredMessages", True),
        ("get_post_details", True),   # snake_case read: no namespace, not caught by "post"
        ("create_issue", False),
    ],
)
def test_read_only_blocks_namespaced_write_tools(tool: str, allowed: bool) -> None:
    from duckclaw.admin_mcp_connectors import tool_allowed_by_policy

    c = {"preset_id": "zoho", "tool_allowlist": ["*"], "tool_denylist": [], "read_only": preset_payload("zoho")["read_only"]}
    assert c["read_only"] is True
    assert tool_allowed_by_policy(c, tool) is allowed


def test_fixed_url_presets_are_not_checked() -> None:
    _validate_user_endpoint({"transport": "streamable_http", "endpoint_url": "", "display_name": "x"}, preset_payload("nexlev"))


def test_refresh_uses_the_connectors_own_url() -> None:
    """The preset has no URL: refreshing with it would break every Zoho connection at its first token renewal."""
    connector = {
        "auth_kind": "bearer",
        "auth_secret_key": "mcp_zoho_t.bearer",
        "tenant_id": "default",
        "owner_email": "admin@example.com",
        "connector_id": "mcp_zoho_t",
        "preset_id": "zoho",
        "endpoint_url": OAUTH_URL,
    }
    values = {"mcp_zoho_t.bearer": "stale", "mcp_zoho_t.refresh": "live-refresh", "mcp_zoho_t.oauth_client_id": "zoho-client"}
    with patch("duckclaw.admin_mcp_connectors.resolve_runtime_setting", side_effect=lambda *a, **k: {"value": values.get(k.get("key"), "")}), \
            patch("duckclaw.admin_mcp_connectors._fetchone",
                  return_value={"value_text": "stale", "updated_at": datetime.now(timezone.utc) - timedelta(hours=2)}), \
            patch("duckclaw.mcp_dcr_oauth.refresh_dcr_access_token",
                  return_value={"access_token": "fresh", "refresh_token": "r2"}) as refresh, \
            patch("duckclaw.mcp_connector_oauth.persist_mcp_connector_oauth_tokens"):
        db = MagicMock()
        db._read_only = True
        assert resolve_connector_bearer_token(db, connector) == "fresh"
    assert refresh.call_args.kwargs["endpoint_url"] == OAUTH_URL
