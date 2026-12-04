import os
import json
import urllib.request
import urllib.error
from typing import Dict, Any, Optional

RESEND_API_URL = "https://api.resend.com/emails"


class UrllibHttpClient:
    """Zero-dependency HTTP client using Python standard library."""
    def post(self, url: str, headers: Dict[str, str], data: Dict[str, Any]) -> Dict[str, Any]:
        req_body = json.dumps(data).encode("utf-8")
        req = urllib.request.Request(url, data=req_body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                resp_text = response.read().decode("utf-8")
                return json.loads(resp_text)
        except urllib.error.HTTPError as e:
            err_text = e.read().decode("utf-8") if e.fp else str(e)
            raise RuntimeError(f"HTTP Error {e.code}: {err_text}")
        except Exception as e:
            raise RuntimeError(f"Network error: {str(e)}")


def dispatch_outreach_email(
    email_payload: Dict[str, Any],
    dry_run: bool = True,
    api_key: Optional[str] = None,
    http_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Dispatches an outreach email payload to the Resend API or executes in dry-run mode.
    """
    to_addr = email_payload.get("to", ["unknown"])[0]

    # 1. Handle Dry-Run Mode
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "id": f"mock_dry_run_{int(os.times()[4] * 1000)}",
            "email": to_addr,
        }

    # 2. Check API Key
    effective_api_key = api_key or os.environ.get("RESEND_API_KEY")
    if not effective_api_key:
        raise ValueError("Missing RESEND_API_KEY in environment or function arguments")

    # 3. HTTP Dispatch
    client = http_client or UrllibHttpClient()
    headers = {
        "Authorization": f"Bearer {effective_api_key}",
        "Content-Type": "application/json",
        "User-Agent": "CMAA-Outreach-Pipeline/1.0",
    }

    try:
        response_data = client.post(RESEND_API_URL, headers=headers, data=email_payload)
        return {
            "ok": True,
            "dry_run": False,
            "id": response_data.get("id", "sent"),
            "email": to_addr,
        }
    except Exception as err:
        return {
            "ok": False,
            "dry_run": False,
            "error": str(err),
            "email": to_addr,
        }


SMTP2GO_API_URL = "https://api.smtp2go.com/v3/email/send"


def to_smtp2go_payload(email_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Converts the Resend-style payload built by build_outreach_email() to SMTP2GO's /email/send JSON."""
    body: Dict[str, Any] = {
        "sender": email_payload["from"],
        "to": list(email_payload.get("to") or []),
        "subject": email_payload.get("subject", ""),
    }
    if email_payload.get("html"):
        body["html_body"] = email_payload["html"]
    if email_payload.get("text"):
        body["text_body"] = email_payload["text"]
    if email_payload.get("bcc"):
        body["bcc"] = list(email_payload["bcc"])
    reply_to = email_payload.get("reply_to")
    if reply_to:
        body["custom_headers"] = [{"header": "Reply-To",
                                   "value": reply_to if isinstance(reply_to, str) else ", ".join(reply_to)}]
    attachments = []
    for att in email_payload.get("attachments") or []:
        name = att.get("filename", "attachment")
        attachments.append({
            "filename": name,
            "fileblob": att.get("content", ""),
            "mimetype": "application/pdf" if name.lower().endswith(".pdf") else "application/octet-stream",
        })
    if attachments:
        body["attachments"] = attachments
    return body


def dispatch_smtp2go_email(
    email_payload: Dict[str, Any],
    dry_run: bool = True,
    api_key: Optional[str] = None,
    http_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """Same contract as dispatch_outreach_email(), but sends through SMTP2GO."""
    to_addr = email_payload.get("to", ["unknown"])[0]
    if dry_run:
        return {"ok": True, "dry_run": True, "id": f"mock_dry_run_smtp2go_{int(os.times()[4] * 1000)}",
                "email": to_addr}

    effective_api_key = api_key or os.environ.get("SMTP2GO_API_KEY")
    if not effective_api_key:
        raise ValueError("Missing SMTP2GO_API_KEY in environment or function arguments")

    client = http_client or UrllibHttpClient()
    headers = {
        "X-Smtp2go-Api-Key": effective_api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "CMAA-Outreach-Pipeline/1.0",
    }
    try:
        resp = client.post(SMTP2GO_API_URL, headers=headers, data=to_smtp2go_payload(email_payload))
        data = (resp or {}).get("data") or {}
        if int(data.get("succeeded") or 0) >= 1 and not data.get("failed"):
            return {"ok": True, "dry_run": False, "id": data.get("email_id", "sent"), "email": to_addr}
        err = data.get("failures") or data.get("error") or resp
        return {"ok": False, "dry_run": False, "error": f"SMTP2GO rejected: {err}", "email": to_addr}
    except Exception as err:
        # 401/403 = our key / account is not allowed to send: not the recipient's fault.
        fatal = any(code in str(err) for code in ("HTTP Error 401", "HTTP Error 403"))
        return {"ok": False, "dry_run": False, "error": str(err), "email": to_addr, "account_error": fatal}
