"""
backend.py — MailForge Pro FastAPI Backend v3.0
CHANGED v3.0:
  - Replaced SMTP sending with Resend API (https://resend.com)
  - /api/test-smtp now tests Resend API key instead of SMTP connection
  - /api/send uses resend.Emails.send() instead of smtplib
  - All SMTP connection helpers removed (no longer needed)
  - Set RESEND_API_KEY environment variable on Render before deploying
Run with: python backend.py
"""

from fastapi import FastAPI, UploadFile, File, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

import asyncio
import base64
import concurrent.futures
import io
import logging
import os
import re
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import dns.resolver
import pandas as pd
import resend

# ─── Logging ─────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# ─── Resend API Key ───────────────────────────────────────────────────────────
resend.api_key = os.environ.get("RESEND_API_KEY", "")

# ─── App ─────────────────────────────────────────────────────────────────────
app = FastAPI(title="MailForge Pro API", version="3.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── Constants ───────────────────────────────────────────────────────────────
DISPOSABLE_DOMAINS = {
    "tempmail.com", "throwaway.com", "mailinator.com", "guerrillamail.com",
    "yopmail.com", "10minutemail.com", "temp-mail.org", "fakeinbox.com",
    "maildrop.cc", "getnada.com", "trashmail.com", "dispostable.com",
    "spamgourmet.com", "throwawaymail.com", "tempail.com", "eyepaste.com",
    "sharklasers.com", "guerrillamail.org", "grr.la", "mailinator.net",
}

ROLE_PREFIXES = {
    "admin", "support", "info", "sales", "contact", "webmaster",
    "postmaster", "hostmaster", "abuse", "noreply", "no-reply",
    "newsletter", "office", "help", "service", "marketing",
    "billing", "accounts", "careers", "jobs", "hr", "team",
    "hello", "enquiries", "inquiries", "feedback",
}

EMAIL_RE = re.compile(
    r"^[a-zA-Z0-9][a-zA-Z0-9._%+\-]*[a-zA-Z0-9]@"
    r"[a-zA-Z0-9][a-zA-Z0-9.\-]*\.[a-zA-Z]{2,}$"
)

# ─── Helpers ─────────────────────────────────────────────────────────────────

def _safe_b64decode(raw: str) -> bytes:
    """Decode base64, stripping data-URL prefix and fixing missing padding."""
    if raw.startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    raw = raw.strip()
    missing = len(raw) % 4
    if missing:
        raw += "=" * (4 - missing)
    return base64.b64decode(raw)


def _validate_syntax(email: str) -> Dict[str, Any]:
    if not email or not isinstance(email, str):
        return {"valid": False, "local": "", "domain": "", "reason": "Empty email"}
    email = email.strip().lower()
    if not EMAIL_RE.match(email):
        return {"valid": False, "local": "", "domain": "", "reason": "Invalid format"}
    try:
        local, domain = email.rsplit("@", 1)
    except ValueError:
        return {"valid": False, "local": "", "domain": "", "reason": "Missing @"}
    if len(email) > 254:
        return {"valid": False, "local": local, "domain": domain, "reason": "Email exceeds 254 chars"}
    if len(local) > 64:
        return {"valid": False, "local": local, "domain": domain, "reason": "Local part exceeds 64 chars"}
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return {"valid": False, "local": local, "domain": domain, "reason": "Bad dots in local part"}
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        return {"valid": False, "local": local, "domain": domain, "reason": "Bad dots in domain"}
    return {"valid": True, "local": local, "domain": domain, "reason": "Valid syntax"}


def _check_mx(domain: str, timeout: int = 6):
    resolver = dns.resolver.Resolver()
    resolver.timeout = timeout
    resolver.lifetime = timeout
    try:
        records = resolver.resolve(domain, "MX")
        hosts = [str(r.exchange).rstrip(".") for r in records]
        return bool(hosts), hosts
    except dns.resolver.NoAnswer:
        try:
            a = resolver.resolve(domain, "A")
            return True, [str(r) for r in a]
        except Exception:
            return False, []
    except Exception:
        return False, []


def _build_html_template(subject: str, plain: str) -> str:
    safe = plain.replace("\n", "<br>") if plain else "Hello from MailForge Pro."
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>{subject}</title></head>
<body style="margin:0;padding:0;background:#f0f4ff;font-family:Arial,Helvetica,sans-serif">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#f0f4ff;padding:40px 0">
<tr><td align="center">
<table width="600" cellpadding="0" cellspacing="0"
       style="max-width:600px;width:100%;background:#fff;border-radius:18px;
              overflow:hidden;box-shadow:0 8px 32px rgba(99,102,241,.12)">
  <tr><td style="background:linear-gradient(135deg,#6366f1,#8b5cf6);padding:44px 40px;text-align:center">
    <h1 style="color:#fff;font-size:1.9rem;margin:0;font-weight:700">{subject}</h1>
  </td></tr>
  <tr><td style="padding:40px">
    <p style="color:#374151;font-size:1.05rem;line-height:1.9;margin:0">{safe}</p>
  </td></tr>
  <tr><td style="background:#f9fafb;padding:20px;text-align:center;
                 color:#9ca3af;font-size:.82rem;border-top:1px solid #e5e7eb">
    Sent via MailForge Pro &nbsp;·&nbsp;
    <a href="#" style="color:#6366f1;text-decoration:none">Unsubscribe</a>
  </td></tr>
</table></td></tr></table>
</body></html>"""


def _extract_inline_b64_images(html: str) -> Tuple[str, List[Dict]]:
    """
    Scan HTML for inline base64 image src attributes and collect them
    so they can be sent as Resend attachments with inline disposition.
    Returns (cleaned_html_with_cid_refs, image_data_list).
    """
    image_data: List[Dict] = []
    pattern = re.compile(
        r'(src=["\'])'
        r'(data:image/(jpeg|jpg|png|gif|webp);base64,([A-Za-z0-9+/=]+))'
        r'(["\'])',
        re.IGNORECASE | re.DOTALL,
    )

    def _replace(m):
        quote     = m.group(1)[4]
        mime_type = m.group(3).lower()
        subtype   = "jpeg" if mime_type in ("jpeg", "jpg") else mime_type
        raw_b64   = m.group(4)
        missing   = len(raw_b64) % 4
        if missing:
            raw_b64 += "=" * (4 - missing)
        try:
            data = base64.b64decode(raw_b64)
        except Exception as e:
            logger.warning(f"  Inline b64 decode error: {e}")
            return m.group(0)

        idx   = len(image_data)
        cid   = f"inline_{idx}_{uuid.uuid4().hex[:8]}@mailforge"
        fname = f"inline_{idx}.{subtype}"
        image_data.append({
            "data":     data,
            "subtype":  subtype,
            "cid":      cid,
            "filename": fname,
        })
        return f'src={quote}cid:{cid}{quote}'

    cleaned_html = pattern.sub(_replace, html)
    return cleaned_html, image_data


def _prepare_images(html: str, images: List[Dict]) -> Tuple[str, List[Dict]]:
    """Decode image data and patch HTML with CID references."""
    image_data: List[Dict] = []
    signature_tag = ""

    for idx, img in enumerate(images):
        raw = img.get("content", "")
        if not raw:
            continue
        try:
            data = _safe_b64decode(raw)
        except Exception as e:
            logger.warning(f"  Image decode error idx={idx}: {e}")
            continue

        fname   = img.get("filename", f"image{idx}.jpg").lower()
        ext     = fname.rsplit(".", 1)[-1] if "." in fname else "jpeg"
        subtype = ext if ext in ("gif", "png", "jpeg", "webp") else "jpeg"
        if subtype == "jpg":
            subtype = "jpeg"

        cid = f"img_{idx}_{uuid.uuid4().hex[:8]}@mailforge"
        image_data.append({
            "data":     data,
            "subtype":  subtype,
            "cid":      cid,
            "filename": img.get("filename", f"img{idx}.{subtype}"),
        })

        data_url = img.get("data_url", "")
        is_sig   = img.get("is_default_gif") or img.get("position") == "signature"

        if is_sig:
            signature_tag = (
                '<table cellpadding="0" cellspacing="0" border="0" style="margin:16px 0 0 0;">'
                '<tr><td style="padding:0;">'
                f'<img src="cid:{cid}" alt="Signature" '
                'style="display:block;height:auto;max-height:160px;width:auto;max-width:480px;"/>'
                '</td></tr></table>'
            )
        elif data_url and data_url in html:
            html = html.replace(data_url, f"cid:{cid}")
        else:
            fname_safe = img.get("filename", "image")
            img_tag = (
                '<table width="100%" cellpadding="0" cellspacing="0" style="margin:24px 0">'
                '<tr><td align="center" style="padding:0 20px">'
                f'<img src="cid:{cid}" alt="{fname_safe}" '
                'style="display:block;height:auto;max-width:560px;width:100%;border-radius:10px;"/>'
                '</td></tr></table>'
            )
            if "<body" in html:
                end = html.find(">", html.find("<body")) + 1
                html = html[:end] + img_tag + html[end:]
            else:
                html = img_tag + html

    if signature_tag:
        placeholder = '<!-- SIGNATURE_PLACEHOLDER -->'
        if placeholder in html:
            html = html.replace(placeholder, signature_tag)
        elif '</body>' in html:
            html = html.replace('</body>', signature_tag + '</body>')
        else:
            html += signature_tag

    return html, image_data


# ─── Routes ──────────────────────────────────────────────────────────────────

@app.get("/api/health")
async def health():
    return {"status": "ok", "timestamp": time.time(), "service": "MailForge Pro API v3.0 (Resend)"}


@app.post("/api/validate-single")
async def validate_single(request: Request):
    """Validate a single email address instantly."""
    try:
        data  = await request.json()
        email = data.get("email", "").strip().lower()
        if not email:
            return JSONResponse(400, {"success": False, "error": "Email is required"})

        syn = _validate_syntax(email)
        if not syn["valid"]:
            return {"success": True, "email": email, "status": "invalid",
                    "reason": syn["reason"], "has_mx": False}

        local, domain = syn["local"], syn["domain"]
        has_mx, _ = _check_mx(domain)
        is_disp   = domain in DISPOSABLE_DOMAINS
        is_role   = local in ROLE_PREFIXES

        if not has_mx:
            status, reason = "invalid", "No MX records — domain cannot receive email"
        elif is_disp:
            status, reason = "risky", "Disposable email domain"
        elif is_role:
            status, reason = "risky", "Role-based email address"
        else:
            status, reason = "valid", "Valid — MX records confirmed"

        return {"success": True, "email": email, "status": status,
                "reason": reason, "has_mx": has_mx,
                "is_disposable": is_disp, "is_role_based": is_role}
    except Exception as e:
        return JSONResponse(500, {"success": False, "error": str(e)})


@app.post("/api/validate")
async def validate_emails(
    file: UploadFile = File(...),
    email_column: str = Form("email"),
):
    try:
        contents = await file.read()
        fname = file.filename or ""

        if fname.endswith(".csv"):
            df = pd.read_csv(io.BytesIO(contents), dtype=str)
        elif fname.endswith((".xlsx", ".xls")):
            df = pd.read_excel(io.BytesIO(contents), dtype=str)
        else:
            lines = contents.decode("utf-8", errors="replace").splitlines()
            df = pd.DataFrame({email_column: [l.strip() for l in lines if l.strip()]})

        if email_column not in df.columns:
            return JSONResponse(400, {"success": False,
                "error": f"Column '{email_column}' not found. Available: {list(df.columns)}"})

        raw    = df[email_column].dropna().astype(str).str.strip().str.lower().unique().tolist()
        emails = [e for e in raw if "@" in e][:500]
        logger.info(f"Validating {len(emails)} emails from {fname}")

        results  = []
        valid_n  = invalid_n = risky_n = disposable_n = 0

        for email in emails:
            syn = _validate_syntax(email)
            if not syn["valid"]:
                results.append({
                    "email": email, "status": "invalid", "domain": syn["domain"],
                    "has_mx": False, "is_disposable": False, "is_role_based": False,
                    "reason": syn["reason"],
                })
                invalid_n += 1
                continue

            local, domain = syn["local"], syn["domain"]
            has_mx, _  = _check_mx(domain)
            is_disp    = domain in DISPOSABLE_DOMAINS
            is_role    = local in ROLE_PREFIXES

            if not has_mx:
                status, reason, risky_n = "risky", "No MX records found", risky_n + 1
            elif is_disp:
                status, reason, risky_n, disposable_n = "risky", "Disposable email domain", risky_n + 1, disposable_n + 1
            elif is_role:
                status, reason, risky_n = "risky", "Role-based email address", risky_n + 1
            else:
                status, reason, valid_n = "valid", "Valid — MX records confirmed", valid_n + 1

            results.append({
                "email": email, "status": status, "domain": domain,
                "has_mx": has_mx, "is_disposable": is_disp, "is_role_based": is_role,
                "reason": reason,
            })

        return {
            "success": True, "results": results,
            "statistics": {
                "total": len(results), "valid": valid_n, "invalid": invalid_n,
                "risky": risky_n, "disposable": disposable_n,
            },
        }
    except Exception as e:
        logger.exception("Validation error")
        return JSONResponse(500, {"success": False, "error": str(e)})


@app.post("/api/test-smtp")
async def test_smtp(
    host: str = Form(...),         # kept for UI compatibility — value ignored
    port: int = Form(587),         # kept for UI compatibility — value ignored
    username: str = Form(""),      # kept for UI compatibility — value ignored
    password: str = Form(""),      # kept for UI compatibility — value ignored
    use_tls: bool = Form(True),
    use_ssl: bool = Form(False),
):
    """
    Tests the Resend API key instead of an SMTP connection.
    The form fields (host/port/user/pass) are accepted so the frontend
    doesn't need to change, but they are not used.
    """
    api_key = resend.api_key
    if not api_key:
        return JSONResponse(400, {
            "success": False,
            "error": "RESEND_API_KEY environment variable is not set. Add it in Render → Environment."
        })

    try:
        # Send a real test to Resend's onboarding address to verify the key works
        resend.Emails.send({
            "from": "MailForge Pro <onboarding@resend.dev>",
            "to":   "delivered@resend.dev",   # Resend's official test address — always succeeds
            "subject": "MailForge Pro — connection test",
            "html": "<p>Connection test from MailForge Pro. If you see this, Resend is working.</p>",
        })
        return {"success": True, "message": "Resend API key is valid ✅ Connection test passed."}
    except Exception as e:
        error_msg = str(e)
        if "API key" in error_msg or "unauthorized" in error_msg.lower() or "403" in error_msg:
            return JSONResponse(401, {"success": False,
                "error": "Invalid Resend API key. Check RESEND_API_KEY in Render → Environment."})
        return JSONResponse(400, {"success": False, "error": f"Resend test failed: {error_msg}"})


@app.post("/api/send")
async def send_emails(request: Request):
    try:
        data        = await request.json()
        recipients  = data.get("recipients", [])
        smtp_cfg    = data.get("smtp_config", {})   # still accepted for compatibility
        subject     = data.get("subject", "No Subject")
        body        = data.get("body", "")
        plain_msg   = data.get("message_plain", "")
        dry_run     = data.get("dry_run", False)
        attachments = data.get("attachments", [])
        images      = data.get("images", [])
        rate        = float(data.get("rate", 0.5))
        max_retries = int(data.get("max_retries", 3))

        logger.info(
            f"Send: {len(recipients)} recipients | "
            f"{len(images)} images | {len(attachments)} attachments | dry={dry_run}"
        )

        if dry_run:
            return {
                "success": True,
                "summary": {
                    "total": len(recipients), "sent": len(recipients),
                    "failed": 0, "dry_run": True,
                },
            }

        if not resend.api_key:
            return JSONResponse(400, {
                "success": False,
                "error": "RESEND_API_KEY is not set. Add it in Render → Environment."
            })

        # ── from address ──────────────────────────────────────────────────────
        # Use verified domain address if configured, else fall back to Resend sandbox
        from_addr = (
            smtp_cfg.get("from_addr")
            or smtp_cfg.get("smtp_user")
            or "MailForge Pro <onboarding@resend.dev>"
        )
        # Ensure "Name <email>" format
        if "@" in from_addr and "<" not in from_addr:
            from_addr = f"MailForge Pro <{from_addr}>"

        # ── Build HTML once (reused for all recipients) ───────────────────────
        if body and body.strip():
            base_html = body
            _is_full_html = (
                body.strip().lower().startswith("<!doctype") or
                "<html" in body.lower()
            )
            if plain_msg and not _is_full_html:
                block = (
                    f'<table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 20px">'
                    f'<tr><td align="center"><table width="100%" cellpadding="0" cellspacing="0" '
                    f'style="max-width:520px;background:#f0f4ff;border-left:4px solid #6366f1;'
                    f'border-radius:0 10px 10px 0;padding:20px 24px">'
                    f'<tr><td style="color:#374151;font-size:.98rem;line-height:1.8">'
                    f'{plain_msg.replace(chr(10), "<br>")}'
                    f'</td></tr></table></td></tr></table>'
                )
                ins = base_html.find(">", base_html.find("<body")) + 1 if "<body" in base_html else 0
                base_html = (base_html[:ins] + block + base_html[ins:]) if ins else block + base_html
        else:
            base_html = (
                '<!DOCTYPE html><html><head><meta charset="UTF-8"></head>'
                '<body style="margin:0;padding:0;font-family:Arial,sans-serif;">'
                '<!-- SIGNATURE_PLACEHOLDER --></body></html>'
            )

        # Extract inline base64 images → convert to attachments with CID
        base_html, inline_image_data = _extract_inline_b64_images(base_html)

        if images:
            final_html, extra_image_data = _prepare_images(base_html, images)
            image_data = inline_image_data + extra_image_data
        else:
            final_html  = base_html
            image_data  = inline_image_data

        # ── Build Resend attachments list (images + file attachments) ─────────
        def _build_resend_attachments() -> List[Dict]:
            parts = []
            # Inline images (CID attachments)
            for img in image_data:
                parts.append({
                    "filename":    img["filename"],
                    "content":     list(img["data"]),   # Resend expects list of ints
                    "content_id":  img["cid"],
                })
            # File attachments
            for att in attachments:
                raw = att.get("content", "")
                if not raw:
                    continue
                try:
                    file_bytes = _safe_b64decode(raw)
                    parts.append({
                        "filename": att.get("filename", "attachment.bin"),
                        "content":  list(file_bytes),
                    })
                except Exception as ae:
                    logger.warning(f"  Attachment error: {ae}")
            return parts

        resend_attachments = _build_resend_attachments()

        # ── Send to each recipient ────────────────────────────────────────────
        sent   = 0
        failed = 0
        failed_emails:  List[str]       = []
        failed_reasons: Dict[str, str]  = {}

        def send_one(recipient: str) -> dict:
            last_error = "Unknown error"
            for attempt in range(max_retries):
                try:
                    logger.info(f"  → {recipient} (attempt {attempt+1})")
                    payload: Dict[str, Any] = {
                        "from":    from_addr,
                        "to":      [recipient],
                        "subject": subject,
                        "html":    final_html,
                    }
                    if resend_attachments:
                        payload["attachments"] = resend_attachments

                    resend.Emails.send(payload)
                    logger.info(f"  ✅ Sent → {recipient}")
                    return {"email": recipient, "success": True}

                except Exception as e:
                    last_error = str(e)[:200]
                    logger.warning(f"  Attempt {attempt+1} failed ({recipient}): {last_error}")
                    # Don't retry auth errors
                    if "API key" in last_error or "unauthorized" in last_error.lower():
                        break
                    if attempt < max_retries - 1:
                        time.sleep(1)

            return {"email": recipient, "success": False, "error": last_error}

        CONCURRENCY = 3
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            futures      = [loop.run_in_executor(pool, send_one, r) for r in recipients]
            results_list = await asyncio.gather(*futures)

        for res in results_list:
            if res["success"]:
                sent += 1
            else:
                failed += 1
                failed_emails.append(res["email"])
                failed_reasons[res["email"]] = res.get("error", "Unknown error")

        return {
            "success": True,
            "summary": {
                "total":          len(recipients),
                "sent":           sent,
                "failed":         failed,
                "failed_emails":  failed_emails,
                "failed_reasons": failed_reasons,
            },
        }

    except Exception as e:
        logger.exception("Send error")
        return JSONResponse(500, {"success": False, "error": str(e)})
    finally:
        logger.info("Campaign complete.")


@app.post("/api/export")
async def export_results(request: Request):
    try:
        body    = await request.json()
        results = body.get("results", [])
        fmt     = body.get("format", "csv")
        if not results:
            return JSONResponse(400, {"success": False, "error": "No results to export"})
        df = pd.DataFrame(results)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        if fmt == "csv":
            return {"success": True, "data": df.to_csv(index=False),
                    "filename": f"validation_{ts}.csv"}
        elif fmt == "json":
            return {"success": True, "data": df.to_dict(orient="records"),
                    "filename": f"validation_{ts}.json"}
        return JSONResponse(400, {"success": False, "error": f"Unsupported format: {fmt}"})
    except Exception as e:
        logger.exception("Export error")
        return JSONResponse(500, {"success": False, "error": str(e)})


# ─── Entry point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    print("""
╔══════════════════════════════════════════════════════════════╗
║         MailForge Pro — Backend API v3.0 (Resend)            ║
╠══════════════════════════════════════════════════════════════╣
║  URL  →  http://localhost:8000                               ║
║  Docs →  http://localhost:8000/docs                          ║
╠══════════════════════════════════════════════════════════════╣
║  v3.0 Changes:                                               ║
║  ✅ Resend API replaces SMTP — no more port blocks on Render  ║
║  ✅ Set RESEND_API_KEY in Render → Environment               ║
║  ✅ /api/test-smtp now validates your Resend API key          ║
║  ✅ Images & attachments forwarded as Resend attachments      ║
╠══════════════════════════════════════════════════════════════╣
║  Resend free tier: 3,000 emails/month                        ║
╚══════════════════════════════════════════════════════════════╝
""")
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")