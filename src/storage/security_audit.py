"""Structured, credential-safe security & governance audit trail (PostgreSQL + JSONL mirror)."""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from pathlib import Path
from typing import Any, Literal, Optional

from src.schemas.common import utc_now_iso
from src.utils.errors import sanitize_error_text

log = logging.getLogger("amber.security_audit")

AuditOutcome = Literal["SUCCESS", "DENIED", "BLOCKED", "ERROR"]

_FORBIDDEN_META_KEYS = frozenset(
    {
        "password",
        "password_hash",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "secret",
        "client_secret",
        "jwt_secret",
        "authorization",
        "cookie",
        "cookies",
        "database_url",
        "api_key",
        "service_role_key",
        "private_key",
        "smtp_password",
        "invite_token",
        "raw_token",
    }
)

_LOCK = threading.RLock()


def _sanitize_metadata(obj: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "[truncated]"
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_low = str(k).strip().lower()
            if key_low in _FORBIDDEN_META_KEYS or any(
                tok in key_low for tok in ("password", "secret", "token", "api_key", "private_key", "authorization")
            ):
                cleaned[str(k)] = "[redacted]"
            else:
                cleaned[str(k)] = _sanitize_metadata(v, depth + 1)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [_sanitize_metadata(item, depth + 1) for item in obj[:25]]
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return sanitize_error_text(str(obj))[:400]


def _default_audit_jsonl_path() -> Path:
    if os.getenv("VERCEL"):
        return Path("/tmp/amber/logs/security_audit.jsonl")
    return Path(os.getcwd()) / "logs" / "security_audit.jsonl"


def record_security_audit(
    store: Optional[Any],
    *,
    action: str,
    outcome: AuditOutcome,
    actor_user_id: str,
    actor_email: Optional[str] = None,
    actor_roles: Optional[list[str] | tuple[str, ...]] = None,
    organization_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
    project_id: Optional[str] = None,
    resource_type: str = "",
    resource_id: Optional[str] = None,
    reason: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    ip_address: Optional[str] = None,
) -> dict[str, Any]:
    """Record a sanitized security/governance event without ever exposing secrets or failing the caller."""
    event_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
    created_at = utc_now_iso()
    safe_meta = _sanitize_metadata(metadata or {})
    safe_reason = sanitize_error_text(reason)[:400] if reason else None
    roles_list = [str(r) for r in (actor_roles or [])]

    entry: dict[str, Any] = {
        "event_id": event_id,
        "organization_id": organization_id,
        "workspace_id": workspace_id,
        "project_id": project_id,
        "actor_user_id": str(actor_user_id or "anonymous"),
        "actor_email": (actor_email or "").strip().lower() or None,
        "actor_roles": roles_list,
        "action": str(action),
        "resource_type": str(resource_type or ""),
        "resource_id": str(resource_id) if resource_id is not None else None,
        "outcome": outcome,
        "reason": safe_reason,
        "metadata": safe_meta,
        "ip_address": ip_address,
        "created_at": created_at,
    }

    # 1. Persist to PostgreSQL security_audit_logs when V2 migration table exists
    if store is not None:
        try:
            with store.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO security_audit_logs (
                        event_id, organization_id, workspace_id, project_id,
                        actor_user_id, actor_email, actor_roles_json,
                        action, resource_type, resource_id, outcome, reason,
                        metadata_json, ip_address, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        organization_id,
                        workspace_id,
                        project_id,
                        entry["actor_user_id"],
                        entry["actor_email"],
                        json.dumps(roles_list),
                        entry["action"],
                        entry["resource_type"],
                        entry["resource_id"],
                        outcome,
                        safe_reason,
                        json.dumps(safe_meta, default=str),
                        ip_address,
                        created_at,
                    ),
                )
        except Exception:
            # Table not yet created on unmigrated DB or transient error; mirror to JSONL safely
            pass

    # 2. Mirror to append-only JSONL file for local/offline auditability
    try:
        fp = _default_audit_jsonl_path()
        with _LOCK:
            fp.parent.mkdir(parents=True, exist_ok=True)
            with fp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
    except Exception as exc:
        log.debug("Security audit JSONL write skipped: %s", sanitize_error_text(exc))

    return entry


def list_security_audit_logs(
    store: Optional[Any],
    *,
    organization_id: str,
    workspace_id: Optional[str] = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return tenant-scoped security audit records strictly filtered by verified organization/workspace."""
    safe_limit = max(1, min(int(limit), 500))
    if store is not None:
        try:
            conn = store._connect()
            try:
                if workspace_id:
                    rows = conn.execute(
                        """
                        SELECT event_id, organization_id, workspace_id, project_id,
                               actor_user_id, actor_email, actor_roles_json,
                               action, resource_type, resource_id, outcome, reason,
                               metadata_json, ip_address, created_at
                        FROM security_audit_logs
                        WHERE organization_id = ? AND workspace_id = ?
                        ORDER BY created_at DESC
                        LIMIT ?
                        """,
                        (organization_id, workspace_id, safe_limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT event_id, organization_id, workspace_id, project_id,
                               actor_user_id, actor_email, actor_roles_json,
                               action, resource_type, resource_id, outcome, reason,
                               metadata_json, ip_address, created_at
                        FROM security_audit_logs
                        WHERE organization_id = ?
                        ORDER BY created_at DESC
                        LIMIT ?
                        """,
                        (organization_id, safe_limit),
                    ).fetchall()
            finally:
                conn.close()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                roles_raw = d.pop("actor_roles_json", "[]")
                meta_raw = d.pop("metadata_json", "{}")
                d["actor_roles"] = json.loads(roles_raw) if isinstance(roles_raw, str) else (roles_raw or [])
                d["metadata"] = json.loads(meta_raw) if isinstance(meta_raw, str) else (meta_raw or {})
                out.append(d)
            return out
        except Exception:
            pass

    # Fallback: read JSONL mirror strictly filtered by organization_id/workspace_id
    fp = _default_audit_jsonl_path()
    if not fp.exists():
        return []
    matched: list[dict[str, Any]] = []
    try:
        with _LOCK:
            lines = fp.read_text(encoding="utf-8").splitlines()
        for raw in reversed(lines):
            if not raw.strip():
                continue
            try:
                item = json.loads(raw)
            except Exception:
                continue
            if item.get("organization_id") != organization_id:
                continue
            if workspace_id and item.get("workspace_id") != workspace_id:
                continue
            matched.append(item)
            if len(matched) >= safe_limit:
                break
    except Exception:
        return []
    return matched
