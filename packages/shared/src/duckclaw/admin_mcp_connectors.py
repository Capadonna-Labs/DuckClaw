"""DB-first MCP connector registry (read paths)."""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

from duckclaw.admin_runtime_settings import resolve_runtime_setting


def _fetchall(result: Any) -> list[Any]:
    if hasattr(result, "fetchall"):
        return list(result.fetchall())
    if isinstance(result, list):
        return result
    return []


def _fetchone(result: Any) -> Any | None:
    if hasattr(result, "fetchone"):
        return result.fetchone()
    rows = _fetchall(result)
    return rows[0] if rows else None


def ensure_admin_mcp_connectors_schema(db: Any) -> None:
    """DDL/migrations only on writable handles; gateway admin routes use read_only=True."""
    if getattr(db, "_read_only", False):
        return
    from duckclaw.schema_migrations import run_pending_migrations

    run_pending_migrations(db)


def _row_to_connector(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        data = row
    else:
        cols = [
            "connector_id",
            "tenant_id",
            "owner_email",
            "display_name",
            "transport",
            "endpoint_url",
            "launch_command",
            "launch_args_json",
            "launch_env_json",
            "auth_kind",
            "auth_secret_key",
            "tool_allowlist_json",
            "tool_denylist_json",
            "read_only",
            "egress_hosts_json",
            "preset_id",
            "enabled",
            "active",
            "metadata_json",
            "created_at",
            "updated_at",
        ]
        data = dict(zip(cols, row))
    allowlist = _json_list(data.get("tool_allowlist_json"))
    denylist = _json_list(data.get("tool_denylist_json"))
    egress = _json_list(data.get("egress_hosts_json"))
    return {
        "connector_id": str(data.get("connector_id") or ""),
        "tenant_id": str(data.get("tenant_id") or "default"),
        "owner_email": str(data.get("owner_email") or ""),
        "display_name": str(data.get("display_name") or ""),
        "transport": str(data.get("transport") or ""),
        "endpoint_url": str(data.get("endpoint_url") or ""),
        "launch_command": str(data.get("launch_command") or ""),
        "launch_args": _json_list(data.get("launch_args_json")),
        "launch_env": _json_dict(data.get("launch_env_json")),
        "auth_kind": str(data.get("auth_kind") or "none"),
        "auth_secret_key": str(data.get("auth_secret_key") or ""),
        "tool_allowlist": allowlist,
        "tool_denylist": denylist,
        "read_only": bool(data.get("read_only", True)),
        "egress_hosts": egress,
        "preset_id": str(data.get("preset_id") or ""),
        "enabled": bool(data.get("enabled", True)),
        "active": bool(data.get("active", True)),
        "metadata": _json_dict(data.get("metadata_json")),
        "created_at": str(data.get("created_at") or ""),
        "updated_at": str(data.get("updated_at") or ""),
    }


def _json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x).strip()]
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if str(x).strip()]
    except json.JSONDecodeError:
        pass
    return []


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    return {}


def list_mcp_connectors(db: Any, *, tenant_id: str = "default", include_inactive: bool = False) -> list[dict[str, Any]]:
    ensure_admin_mcp_connectors_schema(db)
    sql = (
        "SELECT connector_id, tenant_id, owner_email, display_name, transport, endpoint_url, "
        "launch_command, launch_args_json, launch_env_json, auth_kind, auth_secret_key, "
        "tool_allowlist_json, tool_denylist_json, read_only, egress_hosts_json, preset_id, "
        "enabled, active, metadata_json, created_at, updated_at "
        "FROM main.admin_mcp_connectors WHERE tenant_id = ? "
    )
    params: list[Any] = [tenant_id]
    if not include_inactive:
        sql += "AND active = true "
    sql += "ORDER BY display_name, connector_id"
    rows = _fetchall(db.execute(sql, params))
    emails = _connector_account_emails(db, tenant_id)
    out: list[dict[str, Any]] = []
    for row in rows:
        connector = _row_to_connector(row)
        connector["has_auth"] = _connector_has_auth(db, connector)
        connector["account_email"] = emails.get(connector["connector_id"], "")
        connector.pop("auth_secret_key", None)
        out.append(connector)
    return out


def _connector_account_emails(db: Any, tenant_id: str) -> dict[str, str]:
    """connector_id -> account email recorded at the last OAuth (empty for connectors authorized before it existed)."""
    try:
        rows = _fetchall(db.execute(
            "SELECT key, value_text FROM main.admin_runtime_settings "
            "WHERE tenant_id = ? AND domain = 'mcp_connector_account' AND active = true",
            [tenant_id],
        ))
    except Exception:  # noqa: BLE001 (settings table missing on a fresh vault: no emails yet)
        return {}
    out: dict[str, str] = {}
    for r in rows:
        key, value = (r.get("key"), r.get("value_text")) if isinstance(r, dict) else (r[0], r[1])
        out[str(key)] = str(value or "")
    return out


def get_mcp_connector(db: Any, *, connector_id: str, tenant_id: str = "default") -> dict[str, Any] | None:
    ensure_admin_mcp_connectors_schema(db)
    row = _fetchone(
        db.execute(
            "SELECT connector_id, tenant_id, owner_email, display_name, transport, endpoint_url, "
            "launch_command, launch_args_json, launch_env_json, auth_kind, auth_secret_key, "
            "tool_allowlist_json, tool_denylist_json, read_only, egress_hosts_json, preset_id, "
            "enabled, active, metadata_json, created_at, updated_at "
            "FROM main.admin_mcp_connectors WHERE connector_id = ? AND tenant_id = ? LIMIT 1",
            [connector_id, tenant_id],
        )
    )
    if not row:
        return None
    connector = _row_to_connector(row)
    connector["has_auth"] = _connector_has_auth(db, connector)
    connector["account_email"] = _connector_account_emails(db, tenant_id).get(connector_id, "")
    connector.pop("auth_secret_key", None)
    return connector


def get_mcp_connector_runtime(db: Any, *, connector_id: str, tenant_id: str = "default") -> dict[str, Any] | None:
    """Includes auth_secret_key for runtime (not for API responses)."""
    ensure_admin_mcp_connectors_schema(db)
    row = _fetchone(
        db.execute(
            "SELECT connector_id, tenant_id, owner_email, display_name, transport, endpoint_url, "
            "launch_command, launch_args_json, launch_env_json, auth_kind, auth_secret_key, "
            "tool_allowlist_json, tool_denylist_json, read_only, egress_hosts_json, preset_id, "
            "enabled, active, metadata_json, created_at, updated_at "
            "FROM main.admin_mcp_connectors WHERE connector_id = ? AND tenant_id = ? AND active = true AND enabled = true LIMIT 1",
            [connector_id, tenant_id],
        )
    )
    if not row:
        return None
    return _row_to_connector(row)


def _connector_has_auth(db: Any, connector: dict[str, Any]) -> bool:
    kind = str(connector.get("auth_kind") or "none").strip().lower()
    preset = str(connector.get("preset_id") or "").strip().lower()
    from duckclaw.mcp_connector_presets import preset_supports_oauth_pkce, resolve_preset_id

    if resolve_preset_id(preset) == "spotify":
        from duckclaw.mcp_spotify_oauth import spotify_mcp_config_authenticated

        return spotify_mcp_config_authenticated()

    if preset_supports_oauth_pkce(preset) and kind in ("", "none"):
        kind = "bearer"
    if kind in ("", "none"):
        return True
    if kind == "bearer":
        token = resolve_connector_bearer_token(db, connector)
        return bool(token)
    if kind == "adb" or _connector_uses_adb_device(connector):
        from duckclaw.mcp_android_adb import adb_auth_ready, android_device_status

        status = android_device_status()
        return adb_auth_ready(
            adb_connected=bool(status.get("adb_connected")),
            mcp_reachable=bool(status.get("mcp_reachable")),
        )
    return False


def _connector_uses_adb_device(connector: dict[str, Any]) -> bool:
    from duckclaw.mcp_android_adb import connector_uses_adb_auth

    return connector_uses_adb_auth(connector)


def _newest_mcp_connector_secret(
    db: Any, *, key: str, tenant_id: str
) -> tuple[str, Any]:
    """Latest active mcp_connector secret for key/tenant, any actor_email.

    ponytail: OAuth persists under the session actor; connector.owner_email is often
    still ``system``. Prefer newest by updated_at so a fresh user OAuth is not
    shadowed by a stale system row (has_auth=false / invalid_grant loop).
    """
    key = str(key or "").strip()
    if not key:
        return "", None
    row = _fetchone(
        db.execute(
            "SELECT value_text, updated_at FROM main.admin_runtime_settings "
            "WHERE active = true AND domain = 'mcp_connector' AND key = ? AND tenant_id = ? "
            "AND length(trim(coalesce(value_text, ''))) > 0 "
            "ORDER BY updated_at DESC LIMIT 1",
            [key, tenant_id],
        )
    )
    if not row:
        return "", None
    if isinstance(row, dict):
        return str(row.get("value_text") or "").strip(), row.get("updated_at")
    return str(row[0] or "").strip(), (row[1] if len(row) > 1 else None)


def _parse_secret_updated_at(updated_at: Any) -> Any:
    """Normalize DB/runtime updated_at to aware datetime for age checks."""
    if updated_at is None or updated_at == "":
        return None
    if hasattr(updated_at, "tzinfo"):
        from datetime import timezone

        ts = updated_at
        if ts.tzinfo is None:
            return ts.replace(tzinfo=timezone.utc)
        return ts
    text = str(updated_at).strip()
    if not text:
        return None
    try:
        from datetime import datetime, timezone

        # DuckDB / _public_setting often stringify as 'YYYY-MM-DD HH:MM:SS[.fff]'
        for fmt in (
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
        ):
            try:
                return datetime.strptime(text.replace("Z", ""), fmt).replace(
                    tzinfo=timezone.utc
                )
            except ValueError:
                continue
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None


def resolve_connector_bearer_token(db: Any, connector: dict[str, Any]) -> str:
    kind = str(connector.get("auth_kind") or "none").strip().lower()
    if kind in ("", "none"):
        return ""
    secret_key = str(connector.get("auth_secret_key") or "").strip()
    if not secret_key:
        return ""
    tenant_id = str(connector.get("tenant_id") or "default")
    owner = str(connector.get("owner_email") or "system").strip().lower()
    token, updated_at = _newest_mcp_connector_secret(
        db, key=secret_key, tenant_id=tenant_id
    )
    if not token:
        # Fallback: scoped resolve (owner / blank actor) when SQL path is empty.
        for actor in (owner, ""):
            resolved = resolve_runtime_setting(
                db,
                tenant_id=tenant_id,
                actor_email=actor,
                domain="mcp_connector",
                key=secret_key,
            )
            token = str(resolved.get("value") or "").strip()
            if token:
                updated_at = resolved.get("updated_at")
                break

    preset_id = str(connector.get("preset_id") or "").strip().lower()
    from duckclaw.mcp_connector_presets import is_google_workspace_preset, preset_uses_mcp_dcr

    needs_oauth_refresh = is_google_workspace_preset(preset_id) or preset_uses_mcp_dcr(preset_id)
    if not needs_oauth_refresh:
        return token

    connector_id = str(connector.get("connector_id") or "").strip()
    refresh_key = f"{connector_id}.refresh" if connector_id else ""
    refresh = ""
    if refresh_key:
        refresh, _ = _newest_mcp_connector_secret(
            db, key=refresh_key, tenant_id=tenant_id
        )
        if not refresh:
            for actor in (owner, ""):
                resolved = resolve_runtime_setting(
                    db,
                    tenant_id=tenant_id,
                    actor_email=actor,
                    domain="mcp_connector",
                    key=refresh_key,
                )
                refresh = str(resolved.get("value") or "").strip()
                if refresh:
                    break

    # Tokens refreshed by this process win over the hub: their DB-Writer write may
    # not have landed yet, and the rotated refresh token is the only valid one.
    cache_key = (tenant_id, connector_id)
    fresh_window = 1800 if preset_uses_mcp_dcr(preset_id) else 3000
    cached = _REFRESHED_OAUTH.get(cache_key)
    if cached and time.time() - cached[2] < fresh_window:
        return cached[0]
    if cached and cached[1]:
        refresh = cached[1]

    # ponytail: Google (~1h) and Notion access tokens expire; refresh when stale.
    stale = True
    parsed_updated = _parse_secret_updated_at(updated_at)
    if token and parsed_updated is not None:
        try:
            from datetime import datetime, timezone

            age_s = (datetime.now(timezone.utc) - parsed_updated).total_seconds()
            # DCR tokens (Notion, Nexlev) are short-lived; refresh earlier than Google's ~1h window.
            stale_after = 1800 if preset_uses_mcp_dcr(preset_id) else 3000
            stale = age_s > stale_after
        except Exception:
            stale = True
    elif not token:
        stale = True
    elif is_google_workspace_preset(preset_id):
        try:
            import httpx

            info = httpx.get(
                "https://oauth2.googleapis.com/tokeninfo",
                params={"access_token": token},
                timeout=8.0,
            )
            stale = info.status_code >= 400
        except Exception:
            stale = True
    else:
        # Notion: no cheap introspection; age-based above. If no updated_at, force refresh.
        stale = True


    if not stale:
        return token

    if not refresh:
        # Stale access without refresh must not leak a dead bearer (401 loop).
        return ""

    with _OAUTH_REFRESH_LOCK:
        # Re-check: a parallel turn may have just rotated it (reusing the old refresh
        # token would get invalid_grant and kill the connector).
        cached = _REFRESHED_OAUTH.get(cache_key)
        if cached and time.time() - cached[2] < fresh_window:
            return cached[0]
        if cached and cached[1]:
            refresh = cached[1]
        return _refresh_connector_oauth(
            db,
            preset_id=preset_id,
            connector_id=connector_id,
            tenant_id=tenant_id,
            owner=owner,
            refresh=refresh,
            endpoint_url=str(connector.get("endpoint_url") or ""),
        )


# ponytail: one global lock for OAuth refreshes (rare, seconds apart); per-connector
# locks if many connectors refresh at once. Cache is per process, rebuilt from the hub.
_OAUTH_REFRESH_LOCK = threading.Lock()
_REFRESHED_OAUTH: dict[tuple[str, str], tuple[str, str, float]] = {}


def _refresh_connector_oauth(
    db: Any,
    *,
    preset_id: str,
    connector_id: str,
    tenant_id: str,
    owner: str,
    refresh: str,
    endpoint_url: str = "",
) -> str:
    fresh = ""
    new_refresh = refresh
    try:
        from duckclaw.mcp_connector_presets import preset_uses_mcp_dcr

        if preset_uses_mcp_dcr(preset_id):
            from duckclaw.mcp_notion_oauth import (
                refresh_notion_access_token,
                resolve_notion_redirect_uri,
            )

            client_id = ""
            redirect_uri = ""
            # Prefer the DCR client that minted *these* tokens (connector-scoped).
            scoped_key = f"{connector_id}.oauth_client_id" if connector_id else ""
            if scoped_key:
                for actor in (owner, ""):
                    resolved = resolve_runtime_setting(
                        db,
                        tenant_id=tenant_id,
                        actor_email=actor,
                        domain="mcp_connector",
                        key=scoped_key,
                    )
                    client_id = str(resolved.get("value") or "").strip()
                    meta = resolved.get("value_json")
                    if isinstance(meta, dict):
                        redirect_uri = str(meta.get("redirect_uri") or "").strip()
                    if client_id:
                        break
            if not client_id:
                for actor in (owner, ""):
                    resolved = resolve_runtime_setting(
                        db,
                        tenant_id=tenant_id,
                        actor_email=actor,
                        domain="mcp_oauth",
                        key=f"{preset_id}.client_id",
                    )
                    client_id = str(resolved.get("value") or "").strip()
                    meta = resolved.get("value_json")
                    if isinstance(meta, dict) and not redirect_uri:
                        redirect_uri = str(meta.get("redirect_uri") or "").strip()
                    if client_id:
                        break
            if not client_id and preset_id.replace("_", "").isalnum():
                row = _fetchone(
                    db.execute(
                        "SELECT value_text, value_json FROM main.admin_runtime_settings "
                        "WHERE active = true AND domain = 'mcp_oauth' AND key = ? "
                        "AND length(trim(coalesce(value_text, ''))) > 0 "
                        "ORDER BY updated_at DESC LIMIT 1",
                        [f"{preset_id}.client_id"],
                    )
                )
                if row:
                    if isinstance(row, dict):
                        client_id = str(row.get("value_text") or "").strip()
                        meta = row.get("value_json")
                    else:
                        client_id = str(row[0] or "").strip()
                        meta = row[1] if len(row) > 1 else None
                    if isinstance(meta, dict) and not redirect_uri:
                        redirect_uri = str(meta.get("redirect_uri") or "").strip()
                    elif isinstance(meta, str) and meta.strip().startswith("{") and not redirect_uri:
                        try:
                            import json

                            parsed = json.loads(meta)
                            if isinstance(parsed, dict):
                                redirect_uri = str(parsed.get("redirect_uri") or "").strip()
                        except Exception:
                            pass
            if preset_id == "notion":
                tokens = refresh_notion_access_token(
                    refresh,
                    client_id=client_id,
                    redirect_uri=redirect_uri or resolve_notion_redirect_uri(),
                )
            else:
                from duckclaw.mcp_connector_presets import preset_payload
                from duckclaw.mcp_dcr_oauth import refresh_dcr_access_token
                from duckclaw.mcp_higgsfield_oauth import resolve_oauth_redirect_uri

                # The connector's own URL first: presets like Zoho have none (each account pastes its server's URL).
                endpoint = str(endpoint_url or (preset_payload(preset_id) or {}).get("endpoint_url") or "").strip()
                tokens = refresh_dcr_access_token(
                    refresh,
                    endpoint_url=endpoint,
                    client_id=client_id,
                    redirect_uri=redirect_uri or resolve_oauth_redirect_uri(),
                )
            fresh = str(tokens.get("access_token") or "").strip()
            new_refresh = str(tokens.get("refresh_token") or "").strip() or refresh
        else:
            from duckclaw.mcp_google_workspace_oauth import refresh_google_access_token

            fresh = refresh_google_access_token(refresh)
    except Exception:
        fresh = ""
    if not fresh:
        # ponytail: stale/revoked refresh must not leak dead bearer (401 loop).
        import logging

        logging.getLogger(__name__).warning(
            "OAuth refresh rejected connector=%s preset=%s tenant=%s: reconnect it in Admin → MCP "
            "(Google every ~7 days = OAuth app still in 'Testing')",
            connector_id,
            preset_id,
            tenant_id,
        )
        return ""
    _REFRESHED_OAUTH[(tenant_id, connector_id)] = (fresh, new_refresh, time.time())
    try:
        from duckclaw.mcp_connector_oauth import persist_mcp_connector_oauth_tokens

        persist_mcp_connector_oauth_tokens(
            tenant_id=tenant_id,
            actor_email=owner or "system",
            connector_id=connector_id,
            bearer_token=fresh,
            refresh_token=new_refresh,
        )
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(
            "OAuth refresh persist failed connector=%s (kept in-process): %s", connector_id, exc
        )
    return fresh


def list_worker_mcp_connectors(
    db: Any,
    *,
    worker_uid: str,
    tenant_id: str = "default",
) -> list[dict[str, Any]]:
    ensure_admin_mcp_connectors_schema(db)
    rows = _fetchall(
        db.execute(
            """
            SELECT c.connector_id, c.tenant_id, c.owner_email, c.display_name, c.transport, c.endpoint_url,
                   c.launch_command, c.launch_args_json, c.launch_env_json, c.auth_kind, c.auth_secret_key,
                   c.tool_allowlist_json, c.tool_denylist_json, c.read_only, c.egress_hosts_json, c.preset_id,
                   c.enabled, c.active, c.metadata_json, c.created_at, c.updated_at
            FROM main.admin_worker_mcp_grants g
            JOIN main.admin_mcp_connectors c ON c.connector_id = g.connector_id
            WHERE g.worker_uid = ?
              AND g.active = true
              AND c.tenant_id = ?
              AND c.active = true
              AND c.enabled = true
            ORDER BY c.display_name
            """,
            [worker_uid, tenant_id],
        )
    )
    return [_row_to_connector(row) for row in rows]


def resolve_worker_uid(db: Any, *, worker_id: str, tenant_id: str = "default") -> str | None:
    row = _fetchone(
        db.execute(
            "SELECT worker_uid FROM main.admin_worker_catalog "
            "WHERE worker_id = ? AND tenant_id = ? AND active = true LIMIT 1",
            [worker_id, tenant_id],
        )
    )
    if not row:
        return None
    return str(row[0] if not isinstance(row, dict) else row.get("worker_uid") or "")


def validate_connector_egress(connector: dict[str, Any]) -> None:
    transport = str(connector.get("transport") or "").strip().lower()
    if transport != "streamable_http":
        return
    url = str(connector.get("endpoint_url") or "").strip()
    if not url:
        raise ValueError("endpoint_url required for streamable_http")
    host = (urlparse(url).hostname or "").strip().lower()
    if not host:
        raise ValueError("invalid endpoint_url host")
    allowed = {h.strip().lower() for h in connector.get("egress_hosts") or [] if str(h).strip()}
    # "*.example.com" = any subdomain (Zoho gives each account its own host), never the bare domain or a lookalike.
    if allowed and host not in allowed and not any(h.startswith("*.") and host.endswith(h[1:]) for h in allowed):
        raise ValueError(f"egress host not allowed: {host}")


def tool_allowed_by_policy(connector: dict[str, Any], tool_name: str) -> bool:
    name = str(tool_name or "").strip()
    if not name:
        return False
    preset = str(connector.get("preset_id") or "").strip().lower()
    # ponytail: workspacemcp search_corpus fails TaskGroup on the server; Gmail REST covers email.
    if name.lower() == "search_corpus" and (
        preset == "google_workspace"
        or "workspacemcp.googleapis.com" in str(connector.get("endpoint_url") or "").lower()
    ):
        return False
    denylist = {str(x).strip().lower() for x in connector.get("tool_denylist") or [] if str(x).strip()}
    if name.lower() in denylist:
        return False
    allowlist = [str(x).strip() for x in connector.get("tool_allowlist") or [] if str(x).strip()]
    if not allowlist:
        allowed = True
    elif "*" in allowlist:
        allowed = True
    else:
        allowed = name in allowlist
    if not allowed:
        return False
    if not connector.get("read_only", True):
        return True
    lower = name.lower()
    mutating_prefixes = ("create_", "delete_", "update_", "push_", "write_", "remove_", "merge_")
    if lower.startswith(mutating_prefixes):
        return False
    # Namespaced tools (Zoho: ZohoDesk_createTicket, ZohoCliq_post_message): the verb comes after "<Service>_".
    # Only when the namespace is CamelCase, so plain snake_case reads like get_post_details are not caught.
    head, sep, verb = name.partition("_")
    if sep and head != head.lower() and _MUTATING_VERB_RE.match(verb):
        return False
    return True


# ponytail: name-based guard, best effort; a server whose write tools use other verbs needs a tool_denylist.
_MUTATING_VERBS = (
    "create", "delete", "update", "push", "write", "remove", "merge", "add", "edit", "move", "send", "post",
    "upload", "assign", "close", "archive", "set", "patch", "put", "insert", "upsert", "reply", "mark", "invite",
    "approve", "reject", "cancel", "restore", "trash", "share", "rename", "start", "stop", "execute", "run",
    "trigger", "enable", "disable", "regenerate", "verify", "apply", "resolve", "follow", "unfollow", "pin",
    "unpin", "star", "label", "unlabel", "forward", "schedule", "bulk", "import", "copy", "clone", "transfer",
)
# The verb must end the word (createTicket, post_message, AddItem), so Settings / Starred / addresses are reads.
_MUTATING_VERB_RE = re.compile(r"(?i:" + "|".join(_MUTATING_VERBS) + r")(?=_|[A-Z0-9]|$)")
