"""
send_mail.py — Email sending helpers (Resend API edition)
Provides send_one_email, send_bulk_emails, and test_smtp_connection.
Used by both main.py (Streamlit) and backend.py (FastAPI).

CHANGED: All SMTP code replaced with Resend API calls.
Set RESEND_API_KEY environment variable before running.
"""

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

import resend

resend.api_key = os.environ.get("RESEND_API_KEY", "")

logger = logging.getLogger(__name__)


# ─── Connection test ─────────────────────────────────────────────────────────

def test_smtp_connection(
    host: str = "",
    port: int = 587,
    username: str = "",
    password: str = "",
    use_tls: bool = True,
    use_ssl: bool = False,
) -> tuple[bool, str]:
    """
    Tests the Resend API key (parameters kept for API compatibility).
    Returns (success: bool, message: str).
    """
    api_key = resend.api_key
    if not api_key:
        return False, (
            "RESEND_API_KEY is not set. "
            "Add it as an environment variable: export RESEND_API_KEY=re_..."
        )

    try:
        resend.Emails.send({
            "from":    "MailForge Pro <onboarding@resend.dev>",
            "to":      ["delivered@resend.dev"],
            "subject": "MailForge — connection test",
            "html":    "<p>Connection test passed.</p>",
        })
        return True, "Resend API key is valid ✅ Connection test passed."
    except Exception as e:
        msg = str(e)
        if "API key" in msg or "unauthorized" in msg.lower():
            return False, "Invalid Resend API key. Check RESEND_API_KEY environment variable."
        return False, f"Resend test failed: {msg[:200]}"


# ─── Single email ─────────────────────────────────────────────────────────────

def send_one_email(
    smtp_host: str = "",
    smtp_port: int = 587,
    smtp_user: str = "",
    smtp_pass: str = "",
    use_ssl: bool = False,
    use_tls: bool = True,
    from_addr: str = "",
    to_addr: str = "",
    subject: str = "No Subject",
    body: str = "",
    use_html: bool = False,
    attachments: Optional[List[Dict]] = None,
    timeout: int = 30,
    max_retries: int = 3,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Send a single email via Resend API.
    All SMTP parameters are kept for API compatibility but are not used.

    Returns a result dict: {to, status, error, attempts}
    Status values: "sent" | "failed" | "dry-run"
    """
    if dry_run:
        return {"to": to_addr, "status": "dry-run", "error": None, "attempts": 0}

    # Determine from address
    sender = from_addr or smtp_user or "onboarding@resend.dev"
    if "@" in sender and "<" not in sender:
        sender = f"MailForge Pro <{sender}>"

    # Build payload
    if use_html:
        payload: Dict[str, Any] = {
            "from":    sender,
            "to":      [to_addr],
            "subject": subject,
            "html":    body,
        }
    else:
        payload = {
            "from":    sender,
            "to":      [to_addr],
            "subject": subject,
            "text":    body,
        }

    # Add attachments if any
    if attachments:
        import base64
        resend_atts = []
        for att in attachments:
            content = att.get("content", "")
            if not content:
                continue
            try:
                file_bytes = base64.b64decode(content)
                resend_atts.append({
                    "filename": str(att.get("filename", "attachment.bin")),
                    "content":  list(file_bytes),
                })
            except Exception as ae:
                logger.warning(f"Attachment error: {ae}")
        if resend_atts:
            payload["attachments"] = resend_atts

    last_error = "Unknown error"
    for attempt in range(1, max_retries + 1):
        try:
            resend.Emails.send(payload)
            logger.info(f"Sent → {to_addr} (attempt {attempt})")
            return {"to": to_addr, "status": "sent", "error": None, "attempts": attempt}
        except Exception as e:
            last_error = str(e)[:200]
            logger.warning(f"Attempt {attempt}/{max_retries} failed for {to_addr}: {last_error}")
            # Don't retry auth errors
            if "API key" in last_error or "unauthorized" in last_error.lower():
                break
            if attempt < max_retries:
                time.sleep(2)

    return {"to": to_addr, "status": "failed", "error": last_error, "attempts": max_retries}


# ─── Bulk send ────────────────────────────────────────────────────────────────

def send_bulk_emails(
    recipients: List[str],
    smtp_config: Dict[str, Any],
    subject: str = "No Subject",
    body: str = "",
    attachments: Optional[List[Dict]] = None,
    use_html: bool = False,
    dry_run: bool = False,
    workers: int = 3,
    rate_limit: float = 0.5,
    max_retries: int = 3,
) -> List[Dict[str, Any]]:
    """
    Send emails to multiple recipients via Resend using a thread pool.
    smtp_config is still accepted for compatibility; from_addr is read from it.
    Returns a list of result dicts (one per recipient).
    """
    from_addr = (
        smtp_config.get("from_addr")
        or smtp_config.get("from_email")
        or smtp_config.get("username")
        or smtp_config.get("smtp_user")
        or ""
    )

    results: List[Dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(
                send_one_email,
                from_addr=from_addr,
                to_addr=recipient,
                subject=subject,
                body=body,
                use_html=use_html,
                attachments=attachments or [],
                max_retries=max_retries,
                dry_run=dry_run,
            ): recipient
            for recipient in recipients
        }

        for i, future in enumerate(as_completed(future_map)):
            recipient = future_map[future]
            try:
                result = future.result()
            except Exception as e:
                result = {"to": recipient, "status": "failed", "error": str(e), "attempts": 0}
            results.append(result)

            if rate_limit > 0 and i < len(recipients) - 1:
                time.sleep(rate_limit)

    return results