"""Automated, concurrency-safe first-time welcome email workflow for new Google users.

Strictly separated from construction procurement / Vendor Mail workflows:
  - Sends ONLY from Amber Computer's dedicated transactional SMTP sender (`AUTH_SMTP_*`),
    never from vendor procurement credentials (`SMTP_*`) and never from the user's Gmail.
  - Enforces verified TLS (`STARTTLS` with hostname & certificate validation, TLS >= 1.2)
    and never downgrades to unencrypted SMTP.
  - Triggered ONLY for newly created, cryptographically verified Google OAuth users.
  - Never sends retroactively to existing users or to the shared evaluator demo account.
  - Tracks delivery durably in PostgreSQL by verified Supabase user UUID (never frontend localStorage).
  - Uses bounded synchronous transactional delivery within the HTTP request lifecycle (compatible
    with both serverless Python functions and long-lived ASGI servers — no untracked daemon threads),
    persisting `EXECUTED` ONLY after SMTP acceptance and ensuring email failure never invalidates login.
"""
from __future__ import annotations

import html
import json
import logging
import smtplib
import ssl
import threading
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from typing import Any, Optional

from src.auth.security import (
    DEMO_EVALUATOR_EMAILS,
    DEMO_EVALUATOR_NAMES,
    AuthenticatedPrincipal,
)
from src.config import Settings
from src.schemas.common import utc_now_iso
from src.storage.security_audit import record_security_audit
from src.utils.errors import sanitize_error_text

log = logging.getLogger("amber.welcome_email")

WELCOME_EMAIL_SUBJECT = "Welcome to Amber Computer — Your Intelligent Construction Workspace"
WELCOME_SYSTEM_JOB_ID = "AUTH-WELCOME-EMAILS"
_INFLIGHT_LEASE_SECONDS = 180
_SMTP_TIMEOUT_SECONDS = 6.0
_DELIVERY_BUDGET_SECONDS = 12.0
_MAX_SMTP_ATTEMPTS = 2

# In-process lock guarding simultaneous callback threads in the same worker alongside DB locking
_INFLIGHT_USERS_LOCK = threading.Lock()
_INFLIGHT_USER_IDS: set[str] = set()


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _extract_first_name(full_name: Optional[str], email: Optional[str]) -> str:
    clean = " ".join((full_name or "").strip().split())
    if clean and "@" not in clean:
        first = clean.split(" ")[0].strip(".,;:-")
        if first:
            return first[:48]
    if email and "@" in email:
        local = email.split("@", 1)[0].replace(".", " ").replace("_", " ").replace("-", " ").strip()
        if local:
            return local.split(" ")[0].capitalize()[:48]
    return "there"


def _resolve_workspace_url(cfg: Settings, app_origin_hint: Optional[str] = None) -> str:
    raw = (cfg.app_public_url or "").strip().rstrip("/")
    if not raw and app_origin_hint:
        cand = app_origin_hint.strip().rstrip("/")
        allowed_origins = {
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "https://ambercomputer.vercel.app",
            "https://kaya-amber-computer.vercel.app",
        }
        cors_raw = (cfg.cors_origins or "").strip()
        if cors_raw and cors_raw != "*":
            for part in cors_raw.split(","):
                o = part.strip().rstrip("/")
                if o.startswith(("http://", "https://")):
                    allowed_origins.add(o)
        if cand in allowed_origins:
            raw = cand
    if not raw:
        raw = "http://localhost:3000"
    return f"{raw}/chat"


def _resolve_transactional_smtp(cfg: Settings) -> Optional[dict[str, Any]]:
    """Resolve dedicated transactional SMTP settings (`AUTH_SMTP_*`), strictly separate from vendor mail."""
    if not cfg.welcome_email_enabled:
        return None
    host = (cfg.auth_smtp_host or "").strip()
    if not host:
        return None
    port = int(cfg.auth_smtp_port or 587)
    user = (cfg.auth_smtp_user or "").strip()
    raw_password = (cfg.auth_smtp_password or "").strip()
    # Gmail App Passwords are 16 characters; display spaces are ignored if pasted directly
    password = raw_password.replace(" ", "") if host.lower() == "smtp.gmail.com" else raw_password
    if host.lower() == "smtp.gmail.com" and (not user or not password):
        return None
    sender = cfg.auth_from_email or (
        f"Amber Computer <{user}>" if user else "Amber Computer <no-reply@ambercomputer.in>"
    )
    sender = sender.strip().strip('"').strip("'")
    support_email = (cfg.auth_support_email or user or "support@ambercomputer.in").strip().strip('"').strip("'")
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "from_email": sender,
        "support_email": support_email,
    }


def build_welcome_email_content(
    *,
    first_name: str,
    workspace_url: str,
    support_email: str = "support@ambercomputer.in",
) -> tuple[str, str, str]:
    """Return (subject, plain_text_body, responsive_html_body) styled to Amber Computer's brand identity."""
    safe_name = html.escape(first_name)
    safe_url = html.escape(workspace_url, quote=True)
    safe_support = html.escape(support_email)

    plain_text = (
        f"Hi {first_name},\n\n"
        "Welcome to Amber Computer!\n\n"
        "Your account has been successfully created. You now have access to an intelligent "
        "construction workspace designed to simplify project management, procurement, risk "
        "assessment and operational decision-making.\n\n"
        "With Amber Computer, you can:\n"
        "- Investigate project risks and schedule delays.\n"
        "- Compare suppliers and procurement alternatives.\n"
        "- Understand financial and operational impacts.\n"
        "- Coordinate intelligent multi-agent investigations.\n"
        "- Generate professional project reports.\n"
        "- Continue previous conversations and decisions.\n\n"
        "Your workspace is ready.\n"
        f"Open Amber Workspace: {workspace_url}\n\n"
        "You can continue signing in using your Google account. If you prefer email and "
        "password authentication, you can securely establish an Amber password through your "
        "account settings.\n\n"
        "Built to Think. Designed to Act. Engineered to Deliver.\n\n"
        "Regards,\n"
        "The Amber Computer Team\n\n"
        f"If you did not create this account, please contact our support team at {support_email}.\n"
    )

    # Inline-CSS table layout for reliable rendering across Gmail, Outlook, Apple Mail & mobile clients
    features = [
        (
            "&#128737;",
            "Proactive risk intelligence",
            "Investigate project risks, schedule delays and evaluate recovery strategies.",
        ),
        (
            "&#128230;",
            "Intelligent procurement",
            "Compare suppliers, costs, delivery commitments and procurement alternatives.",
        ),
        (
            "&#128202;",
            "Financial &amp; operational clarity",
            "Understand budget exposure, commitments and operational impacts.",
        ),
        (
            "&#128279;",
            "Multi-agent intelligence",
            "Coordinate specialized AI agents to solve complex construction objectives.",
        ),
        (
            "&#128196;",
            "Executive reporting",
            "Generate clear, management-ready project and procurement reports.",
        ),
        (
            "&#128172;",
            "Persistent workspace memory",
            "Continue previous conversations, approvals and decisions seamlessly.",
        ),
    ]

    feature_rows_html = "\n".join(
        f"""
        <tr>
          <td style="padding: 0 0 14px 0;">
            <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">
              <tr>
                <td width="40" valign="top" style="padding-top: 2px;">
                  <div style="width: 34px; height: 34px; line-height: 34px; text-align: center; background-color: #EFE9DC; border: 1px solid #E2D8C5; border-radius: 8px; font-size: 15px; color: #9A6B19;">
                    {icon}
                  </div>
                </td>
                <td valign="top" style="padding-left: 12px;">
                  <div style="font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 14px; font-weight: 700; color: #102033; line-height: 1.35;">
                    {title}
                  </div>
                  <div style="font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 13px; color: #5B6675; line-height: 1.45; margin-top: 2px;">
                    {desc}
                  </div>
                </td>
              </tr>
            </table>
          </td>
        </tr>
        """
        for icon, title, desc in features
    )

    html_body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(WELCOME_EMAIL_SUBJECT)}</title>
</head>
<body style="margin: 0; padding: 0; background-color: #F2EEE6; -webkit-font-smoothing: antialiased;">
  <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="background-color: #F2EEE6; padding: 28px 14px;">
    <tr>
      <td align="center">
        <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="max-width: 600px; background-color: #FAF8F4; border: 1px solid #E4DCCE; border-radius: 12px; overflow: hidden;">
          <!-- Dark Navy Header with Amber Accent -->
          <tr>
            <td style="background-color: #0F2137; padding: 22px 28px 20px 28px; border-bottom: 3px solid #D99B26;">
              <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">
                <tr>
                  <td width="38" valign="middle">
                    <div style="width: 32px; height: 32px; line-height: 32px; text-align: center; border-radius: 8px; background-color: #172E4A; border: 1px solid #D99B26; color: #E5A82E; font-family: 'Segoe UI', Arial, sans-serif; font-size: 15px; font-weight: 700;">
                      A
                    </div>
                  </td>
                  <td valign="middle" style="padding-left: 12px;">
                    <div style="font-family: 'Segoe UI', Arial, sans-serif; font-size: 10.5px; font-weight: 700; letter-spacing: 0.14em; text-transform: uppercase; color: #E5A82E; line-height: 1.2;">
                      AMBER COMPUTER
                    </div>
                    <div style="font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 19px; font-weight: 700; color: #FFFFFF; line-height: 1.25; margin-top: 3px;">
                      Welcome to your workspace
                    </div>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- Main Ivory Content -->
          <tr>
            <td style="padding: 28px 28px 22px 28px; background-color: #FAF8F4;">
              <h1 style="margin: 0 0 10px 0; font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 21px; font-weight: 700; color: #102033; line-height: 1.3;">
                Welcome aboard, {safe_name}.
              </h1>
              <p style="margin: 0 0 12px 0; font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 14.5px; color: #1F2937; line-height: 1.55;">
                Hi {safe_name}, your account has been successfully created and your intelligent construction workspace is ready.
              </p>
              <p style="margin: 0 0 20px 0; font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 14px; color: #374151; line-height: 1.6;">
                Amber helps you simplify project management, procurement, risk assessment and operational decision-making — turning construction intelligence into actionable outcomes.
              </p>

              <!-- Capability Rows -->
              <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="margin: 0 0 10px 0;">
                {feature_rows_html}
              </table>

              <!-- Primary Workspace CTA Button -->
              <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="margin: 14px 0 16px 0;">
                <tr>
                  <td align="center" bgcolor="#0F2137" style="border-radius: 8px;">
                    <a href="{safe_url}" target="_blank" rel="noopener noreferrer" style="display: block; padding: 14px 24px; font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 14.5px; font-weight: 700; color: #FFFFFF; text-decoration: none; text-align: center;">
                      Open Amber Workspace
                    </a>
                  </td>
                </tr>
              </table>

              <p style="margin: 0 0 20px 0; font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 12.5px; color: #5B6675; line-height: 1.55;">
                You can continue signing in using your Google account. If you prefer email and password authentication, you can securely establish an Amber password anytime through your account settings.
              </p>

              <div style="height: 1px; background-color: #E4DCCE; margin: 18px 0;"></div>

              <p style="margin: 0 0 8px 0; font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 13.5px; font-weight: 700; color: #102033;">
                Built to Think. Designed to Act. Engineered to Deliver.
              </p>
              <p style="margin: 0 0 12px 0; font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 13px; color: #5B6675; line-height: 1.5;">
                Regards,<br />The Amber Computer Team
              </p>
              <p style="margin: 0; font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif; font-size: 11.5px; color: #6B7280; line-height: 1.45;">
                If you did not create this account, please contact our support team at
                <a href="mailto:{safe_support}" style="color: #102033; text-decoration: underline;">{safe_support}</a>.
              </p>
            </td>
          </tr>

          <!-- Footer -->
          <tr>
            <td align="center" style="background-color: #EFECE4; border-top: 1px solid #E4DCCE; padding: 16px 24px;">
              <div style="font-family: 'Segoe UI', Arial, sans-serif; font-size: 12px; color: #5B6675; line-height: 1.5;">
                &copy; 2026 Amber Computer
              </div>
              <div style="font-family: 'Segoe UI', Arial, sans-serif; font-size: 11.5px; color: #6B7280; margin-top: 2px;">
                Agentic Intelligence for Construction
              </div>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""
    return WELCOME_EMAIL_SUBJECT, plain_text, html_body


def _ensure_welcome_system_job(conn: Any) -> None:
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO jobs (
            job_id, thread_id, objective, status, current_sim_day,
            as_of_date, confidence_threshold, plan_version, created_at, updated_at
        ) VALUES (?, ?, ?, 'RUNNING', 1, ?, 0.75, 0, ?, ?)
        ON CONFLICT(job_id) DO NOTHING
        """,
        (
            WELCOME_SYSTEM_JOB_ID,
            WELCOME_SYSTEM_JOB_ID,
            "Transactional first-time user welcome email delivery ledger",
            now[:10],
            now,
            now,
        ),
    )


def _pg_table_exists(conn: Any, qualified_name: str) -> bool:
    """Check PostgreSQL table existence without throwing or aborting an active transaction."""
    row = conn.execute("SELECT to_regclass(?) AS tbl", (qualified_name,)).fetchone()
    if row is None:
        return False
    val = row["tbl"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
    return val is not None


def _check_and_claim_delivery(
    store: Any,
    *,
    user_id: str,
    email: str,
    account_created_at: Optional[str],
    max_age_seconds: int,
) -> tuple[bool, str, str]:
    """Atomically verify eligibility & claim a server-side delivery lease in PostgreSQL.

    Returns (should_send, reason, idempotency_key).
    NEVER marks an email as EXECUTED/SENT here — only records an in-flight SENDING lease.
    """
    idem_key = f"welcome_email:{user_id}"
    now_dt = datetime.now(timezone.utc)
    now_iso = utc_now_iso()

    # 1. Freshness guard: prevent retroactive welcome emails to pre-existing accounts
    created_dt = _parse_iso_utc(account_created_at)
    if created_dt is None:
        return False, "missing_account_created_at", idem_key
    age_seconds = (now_dt - created_dt).total_seconds()
    if age_seconds > float(max_age_seconds):
        return False, "existing_account_not_new", idem_key

    with store.transaction(immediate=True) as conn:
        # Serialize concurrent callbacks for the same verified user UUID across workers
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (idem_key,))

        # 2. If dedicated welcome_email_deliveries migration table exists, honor it safely
        has_dedicated = _pg_table_exists(conn, "public.welcome_email_deliveries")
        if has_dedicated:
            row_d = conn.execute(
                "SELECT status, updated_at FROM welcome_email_deliveries WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row_d is not None:
                st_d = str(row_d["status"] or "").upper()
                if st_d == "SENT":
                    return False, "already_sent", idem_key
                if st_d == "SENDING":
                    upd = _parse_iso_utc(row_d["updated_at"])
                    if upd and (now_dt - upd).total_seconds() < _INFLIGHT_LEASE_SECONDS:
                        return False, "already_in_progress", idem_key

        # 3. Also guard against existing users who already have conversation history in Amber
        if _pg_table_exists(conn, "public.conversations"):
            prior_conv = conn.execute(
                "SELECT 1 FROM conversations WHERE user_id = ? LIMIT 1",
                (user_id,),
            ).fetchone()
            if prior_conv is not None:
                return False, "existing_user_has_history", idem_key

        # 4. Check PostgreSQL action_log ledger (durable even without optional 004 migration)
        _ensure_welcome_system_job(conn)
        already_exec = conn.execute(
            """
            SELECT log_id FROM action_log
            WHERE idempotency_key = ? AND status = 'EXECUTED'
            LIMIT 1
            """,
            (idem_key,),
        ).fetchone()
        if already_exec is not None:
            return False, "already_sent", idem_key

        inflight = conn.execute(
            """
            SELECT log_id, created_at FROM action_log
            WHERE idempotency_key = ? AND status = 'SENDING'
            ORDER BY log_id DESC LIMIT 1
            """,
            (idem_key,),
        ).fetchone()
        if inflight is not None:
            lease_dt = _parse_iso_utc(inflight["created_at"])
            if lease_dt and (now_dt - lease_dt).total_seconds() < _INFLIGHT_LEASE_SECONDS:
                return False, "already_in_progress", idem_key

        # 5. Record SENDING claim (NOT marked SENT/EXECUTED until SMTP accepts the message)
        claim_req = {
            "user_id": user_id,
            "recipient_domain": email.split("@", 1)[-1] if "@" in email else "",
            "account_created_at": account_created_at,
        }
        conn.execute(
            """
            INSERT INTO action_log (
                job_id, step_id, simulated_day, actor, action_type,
                idempotency_key, status, request_json, response_json, created_at
            ) VALUES (?, ?, 1, 'auth_welcome_mailer', 'send_welcome_email', ?, 'SENDING', ?, ?, ?)
            """,
            (
                WELCOME_SYSTEM_JOB_ID,
                f"WELCOME-{user_id[:12]}",
                idem_key,
                json.dumps(claim_req),
                json.dumps({"state": "claimed"}),
                now_iso,
            ),
        )
        if has_dedicated:
            conn.execute(
                """
                INSERT INTO welcome_email_deliveries (
                    user_id, email, status, attempt_count, created_at, updated_at
                ) VALUES (?, ?, 'SENDING', 0, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    status = 'SENDING',
                    updated_at = excluded.updated_at
                """,
                (user_id, email, now_iso, now_iso),
            )

    return True, "claimed", idem_key


def _record_delivery_outcome(
    store: Any,
    *,
    user_id: str,
    email: str,
    idem_key: str,
    status: str,
    attempt_count: int,
    message_id: Optional[str] = None,
    provider_host: Optional[str] = None,
    error_detail: Optional[str] = None,
) -> None:
    """Persist final verified outcome (`EXECUTED` ONLY after SMTP acceptance, otherwise `FAILED`)."""
    now_iso = utc_now_iso()
    safe_err = sanitize_error_text(error_detail)[:300] if error_detail else None
    payload = {
        "user_id": user_id,
        "recipient_domain": email.split("@", 1)[-1] if "@" in email else "",
        "attempt_count": attempt_count,
        "provider_host": provider_host,
        "message_id": message_id,
        "error": safe_err,
        "recorded_at": now_iso,
    }
    try:
        with store.transaction(immediate=True) as conn:
            _ensure_welcome_system_job(conn)
            if status == "EXECUTED":
                conn.execute(
                    """
                    INSERT INTO action_log (
                        job_id, step_id, simulated_day, actor, action_type,
                        idempotency_key, status, request_json, response_json, created_at
                    ) VALUES (?, ?, 1, 'auth_welcome_mailer', 'send_welcome_email', ?, 'EXECUTED', ?, ?, ?)
                    ON CONFLICT DO NOTHING
                    """,
                    (
                        WELCOME_SYSTEM_JOB_ID,
                        f"WELCOME-{user_id[:12]}",
                        idem_key,
                        json.dumps({"user_id": user_id}),
                        json.dumps(payload),
                        now_iso,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO action_log (
                        job_id, step_id, simulated_day, actor, action_type,
                        idempotency_key, status, request_json, response_json, created_at
                    ) VALUES (?, ?, 1, 'auth_welcome_mailer', 'send_welcome_email', ?, ?, ?, ?, ?)
                    """,
                    (
                        WELCOME_SYSTEM_JOB_ID,
                        f"WELCOME-{user_id[:12]}",
                        idem_key,
                        status,
                        json.dumps({"user_id": user_id}),
                        json.dumps(payload),
                        now_iso,
                    ),
                )
            if _pg_table_exists(conn, "public.welcome_email_deliveries"):
                ded_status = "SENT" if status == "EXECUTED" else "FAILED"
                conn.execute(
                    """
                    UPDATE welcome_email_deliveries
                    SET status = ?, attempt_count = ?, provider_message_id = ?,
                        last_error = ?, sent_at = COALESCE(?, sent_at), updated_at = ?
                    WHERE user_id = ?
                    """,
                    (
                        ded_status,
                        attempt_count,
                        message_id,
                        safe_err,
                        now_iso if status == "EXECUTED" else None,
                        now_iso,
                        user_id,
                    ),
                )
    except Exception as exc:
        log.warning("Could not persist welcome email outcome for %s: %s", user_id, sanitize_error_text(exc))


def _build_verified_tls_context() -> ssl.SSLContext:
    """Create strict TLS context with certificate and hostname verification (TLS 1.2+)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    if hasattr(ssl, "TLSVersion"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _send_via_smtp_with_retries(
    *,
    smtp_cfg: dict[str, Any],
    to_email: str,
    subject: str,
    plain_text: str,
    html_body: str,
    idem_key: str,
) -> tuple[bool, int, Optional[str], Optional[str]]:
    """Send transactional email via verified-TLS SMTP with bounded timeouts and deadline budget."""
    _, sender_addr = parseaddr(smtp_cfg["from_email"])
    msgid_domain = (
        sender_addr.split("@", 1)[1].strip()
        if "@" in sender_addr and sender_addr.split("@", 1)[1].strip()
        else "ambercomputer.in"
    )
    msg_id = make_msgid(domain=msgid_domain)
    msg = EmailMessage()
    msg["From"] = smtp_cfg["from_email"]
    msg["To"] = to_email
    if smtp_cfg.get("support_email"):
        msg["Reply-To"] = smtp_cfg["support_email"]
    msg["Subject"] = subject
    msg["Message-ID"] = msg_id
    msg["X-Amber-Idempotency-Key"] = idem_key
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(plain_text, subtype="plain", charset="utf-8")
    msg.add_alternative(html_body, subtype="html", charset="utf-8")

    host = str(smtp_cfg["host"])
    port = int(smtp_cfg["port"])
    tls_ctx = _build_verified_tls_context()
    deadline = time.monotonic() + _DELIVERY_BUDGET_SECONDS

    last_err: Optional[str] = None
    attempts_made = 0
    for attempt in range(1, _MAX_SMTP_ATTEMPTS + 1):
        remaining = deadline - time.monotonic()
        if remaining < 2.0:
            last_err = last_err or "SMTP delivery time budget exhausted."
            break
        attempts_made = attempt
        attempt_timeout = max(2.0, min(_SMTP_TIMEOUT_SECONDS, remaining))
        try:
            if port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=attempt_timeout, context=tls_ctx) as smtp:
                    smtp.ehlo()
                    if smtp_cfg["user"] and smtp_cfg["password"]:
                        smtp.login(smtp_cfg["user"], smtp_cfg["password"])
                    smtp.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=attempt_timeout) as smtp:
                    smtp.ehlo()
                    # Mandatory STARTTLS with certificate verification — never downgrade to cleartext
                    smtp.starttls(context=tls_ctx)
                    smtp.ehlo()
                    if smtp_cfg["user"] and smtp_cfg["password"]:
                        smtp.login(smtp_cfg["user"], smtp_cfg["password"])
                    smtp.send_message(msg)
            return True, attempts_made, msg_id, None
        except (
            smtplib.SMTPAuthenticationError,
            smtplib.SMTPRecipientsRefused,
            smtplib.SMTPSenderRefused,
            ssl.SSLError,
        ) as exc:
            # Non-transient auth, recipient, or TLS verification failures: do not retry
            last_err = sanitize_error_text(exc)
            break
        except Exception as exc:
            last_err = sanitize_error_text(exc)
            if attempt < _MAX_SMTP_ATTEMPTS:
                sleep_for = min(0.5, max(0.0, deadline - time.monotonic() - 2.5))
                if sleep_for > 0.0:
                    time.sleep(sleep_for)
    return False, max(1, attempts_made), None, last_err


def schedule_welcome_email_if_eligible(
    *,
    store: Any,
    cfg: Settings,
    principal: AuthenticatedPrincipal,
    account_created_at: Optional[str],
    app_origin_hint: Optional[str] = None,
) -> dict[str, Any]:
    """Validate eligibility and execute bounded synchronous transactional welcome email delivery.

    Runs synchronously within the HTTP request lifecycle (executed off the ASGI event loop via
    Starlette/AnyIO threadpool) so serverless runtimes never kill delivery or status persistence
    before completion. Failures are recorded durably and never invalidate user authentication.
    """
    email = (principal.email or "").strip().lower()
    user_id = (principal.user_id or "").strip()

    # Strict eligibility checks: Google OAuth only, verified email, never shared demo account
    if not user_id or not email or "@" not in email:
        return {"status": "not_eligible", "reason": "missing_verified_identity"}
    if principal.auth_provider != "google":
        return {"status": "not_eligible", "reason": "non_google_provider"}
    if not principal.email_verified:
        return {"status": "not_eligible", "reason": "email_not_verified"}
    if email in DEMO_EVALUATOR_EMAILS or (principal.full_name or "").strip().lower() in DEMO_EVALUATOR_NAMES:
        return {"status": "not_eligible", "reason": "shared_demo_account_excluded"}

    smtp_cfg = _resolve_transactional_smtp(cfg)
    if smtp_cfg is None:
        return {
            "status": "unconfigured",
            "reason": "WELCOME_EMAIL_ENABLED=true and AUTH_SMTP_HOST/USER/PASSWORD are required to send transactional welcome emails.",
        }

    with _INFLIGHT_USERS_LOCK:
        if user_id in _INFLIGHT_USER_IDS:
            return {"status": "already_in_progress", "reason": "concurrent_callback_suppressed"}
        _INFLIGHT_USER_IDS.add(user_id)

    try:
        try:
            should_send, reason, idem_key = _check_and_claim_delivery(
                store,
                user_id=user_id,
                email=email,
                account_created_at=account_created_at,
                max_age_seconds=cfg.welcome_email_new_account_max_age_seconds,
            )
        except Exception as exc:
            log.warning("Welcome email eligibility check failed for %s: %s", user_id, sanitize_error_text(exc))
            return {"status": "deferred", "reason": "ledger_unavailable"}

        if not should_send:
            return {"status": reason, "reason": reason}

        first_name = _extract_first_name(principal.full_name, email)
        workspace_url = _resolve_workspace_url(cfg, app_origin_hint=app_origin_hint)
        subject, plain_text, html_body = build_welcome_email_content(
            first_name=first_name,
            workspace_url=workspace_url,
            support_email=smtp_cfg["support_email"],
        )

        ok, attempts, msg_id, err_detail = _send_via_smtp_with_retries(
            smtp_cfg=smtp_cfg,
            to_email=email,
            subject=subject,
            plain_text=plain_text,
            html_body=html_body,
            idem_key=idem_key,
        )
        _record_delivery_outcome(
            store,
            user_id=user_id,
            email=email,
            idem_key=idem_key,
            status="EXECUTED" if ok else "FAILED",
            attempt_count=attempts,
            message_id=msg_id,
            provider_host=smtp_cfg["host"],
            error_detail=err_detail,
        )
        record_security_audit(
            store,
            action="auth.welcome_email",
            outcome="SUCCESS" if ok else "ERROR",
            actor_user_id=user_id,
            actor_email=email,
            actor_roles=principal.roles,
            resource_type="welcome_email",
            resource_id=idem_key,
            reason=err_detail,
            metadata={"attempts": attempts, "message_id": msg_id},
        )
        if ok:
            return {"status": "sent", "idempotency_key": idem_key, "attempts": attempts}
        return {
            "status": "failed",
            "idempotency_key": idem_key,
            "attempts": attempts,
            "reason": "smtp_delivery_failed",
        }
    finally:
        with _INFLIGHT_USERS_LOCK:
            _INFLIGHT_USER_IDS.discard(user_id)
