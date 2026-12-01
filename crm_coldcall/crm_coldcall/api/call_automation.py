"""Provider-independent call automation foundation.

Supports initiating outgoing calls through a configured telephony provider.
If no provider is configured, runs in mock/test mode and still creates/updates
CRM Call Log records so the workflow can be tested safely.

No credentials are invented. Real calls only occur when a supported provider is
configured with valid credentials in site config or Cold Call Telephony Settings.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import frappe
from frappe import _
from frappe.utils import now_datetime

from crm_coldcall.api.agent_access import is_admin, is_restricted_agent


SUPPORTED_PROVIDERS = {"mock", "twilio"}


def _conf(name: str, default=None):
    try:
        return frappe.conf.get(name, default)
    except Exception:
        return default


def get_telephony_settings() -> dict[str, Any]:
    """Read telephony config from Single DocType, falling back to site_config."""
    settings = {
        "enabled": bool(_conf("cold_call_telephony_enabled", False)),
        "provider": (_conf("cold_call_telephony_provider") or "mock").strip().lower(),
        "from_number": _conf("cold_call_telephony_from_number") or "",
        "twilio_account_sid": _conf("cold_call_twilio_account_sid") or "",
        "twilio_auth_token": _conf("cold_call_twilio_auth_token") or "",
        "twilio_api_base": _conf("cold_call_twilio_api_base") or "https://api.twilio.com",
        "mock_mode": True,
    }

    if frappe.db.exists("DocType", "Cold Call Telephony Settings"):
        try:
            doc = frappe.get_single("Cold Call Telephony Settings")
            settings.update(
                {
                    "enabled": bool(doc.get("enabled")),
                    "provider": (doc.get("provider") or settings["provider"] or "mock").strip().lower(),
                    "from_number": doc.get("from_number") or settings["from_number"],
                    "twilio_account_sid": doc.get("twilio_account_sid") or settings["twilio_account_sid"],
                    "twilio_auth_token": doc.get_password("twilio_auth_token")
                    if doc.get("twilio_auth_token")
                    else settings["twilio_auth_token"],
                    "twilio_api_base": doc.get("twilio_api_base") or settings["twilio_api_base"],
                }
            )
        except Exception:
            frappe.logger().warning("[crm_coldcall] telephony settings read failed", exc_info=True)

    provider = settings.get("provider") or "mock"
    settings["provider"] = provider if provider in SUPPORTED_PROVIDERS else "mock"
    settings["mock_mode"] = (not settings.get("enabled")) or settings["provider"] == "mock"
    return settings


@dataclass
class CallResult:
    ok: bool
    provider: str
    status: str
    external_id: str | None = None
    recording_url: str | None = None
    duration: float | None = None
    message: str = ""
    raw: dict[str, Any] | None = None


class TelephonyProvider:
    name = "mock"

    def __init__(self, settings: dict[str, Any]):
        self.settings = settings

    def initiate_call(self, *, to_number: str, from_number: str, reference_doctype: str, reference_docname: str) -> CallResult:
        raise NotImplementedError


class MockTelephonyProvider(TelephonyProvider):
    name = "mock"

    def initiate_call(self, *, to_number: str, from_number: str, reference_doctype: str, reference_docname: str) -> CallResult:
        ext = f"MOCK-{frappe.generate_hash(length=10).upper()}"
        return CallResult(
            ok=True,
            provider="mock",
            status="Queued",
            external_id=ext,
            message="Mock call created. No real telephony provider configured.",
            raw={"mode": "mock", "to": to_number, "from": from_number, "reference": f"{reference_doctype}:{reference_docname}"},
        )


class TwilioTelephonyProvider(TelephonyProvider):
    name = "twilio"

    def initiate_call(self, *, to_number: str, from_number: str, reference_doctype: str, reference_docname: str) -> CallResult:
        sid = (self.settings.get("twilio_account_sid") or "").strip()
        token = (self.settings.get("twilio_auth_token") or "").strip()
        if not sid or not token:
            return CallResult(ok=False, provider="twilio", status="Failed", message="Twilio credentials are not configured.")
        if not from_number:
            return CallResult(ok=False, provider="twilio", status="Failed", message="Twilio from_number is required.")

        url = f"{self.settings.get('twilio_api_base', 'https://api.twilio.com').rstrip('/')}/2010-04-01/Accounts/{sid}/Calls.json"
        callback_url = frappe.utils.get_url("/api/method/crm_coldcall.api.call_automation.telephony_webhook")
        payload = {
            "To": to_number,
            "From": from_number,
            "Url": "http://demo.twilio.com/docs/voice.xml",
            "StatusCallback": callback_url,
            "StatusCallbackEvent": ["initiated", "ringing", "answered", "completed"],
            "StatusCallbackMethod": "POST",
        }
        try:
            import requests

            resp = requests.post(url, data=payload, auth=(sid, token), timeout=20)
            data = resp.json() if resp.content else {}
            if resp.status_code >= 400:
                return CallResult(
                    ok=False,
                    provider="twilio",
                    status="Failed",
                    external_id=data.get("sid"),
                    message=data.get("message") or f"Twilio error {resp.status_code}",
                    raw=data,
                )
            return CallResult(
                ok=True,
                provider="twilio",
                status=(data.get("status") or "queued").replace("-", " ").title(),
                external_id=data.get("sid"),
                duration=float(data["duration"]) if data.get("duration") not in (None, "") else None,
                message="Call initiated via Twilio.",
                raw=data,
            )
        except Exception as exc:
            frappe.logger().warning("[crm_coldcall] twilio initiate failed", exc_info=True)
            return CallResult(ok=False, provider="twilio", status="Failed", message=str(exc))


def get_provider(settings: dict[str, Any] | None = None) -> TelephonyProvider:
    settings = settings or get_telephony_settings()
    provider = settings.get("provider") or "mock"
    if settings.get("mock_mode") or provider == "mock":
        return MockTelephonyProvider(settings)
    if provider == "twilio":
        return TwilioTelephonyProvider(settings)
    return MockTelephonyProvider(settings)


def _resolve_target_phone(reference_doctype: str, reference_docname: str) -> str | None:
    dt = reference_doctype or "CRM Lead"
    if not reference_docname or not frappe.db.exists("DocType", dt):
        return None
    for field in ("mobile_no", "phone", "cell_number", "mobile"):
        try:
            value = frappe.db.get_value(dt, reference_docname, field)
        except Exception:
            value = None
        if value:
            return str(value).strip()
    if dt == "CRM Lead":
        # Fallback to primary contact phone if lead has linked contact-like fields.
        for field in ("contact", "primary_contact"):
            try:
                contact = frappe.db.get_value(dt, reference_docname, field)
            except Exception:
                contact = None
            if contact and frappe.db.exists("Contact", contact):
                for cfield in ("mobile_no", "phone"):
                    try:
                        value = frappe.db.get_value("Contact", contact, cfield)
                    except Exception:
                        value = None
                    if value:
                        return str(value).strip()
    return None


def _ensure_call_log(reference_doctype: str, reference_docname: str, to_number: str, result: CallResult) -> str:
    doc = frappe.new_doc("CRM Call Log")
    doc.type = "Outgoing"
    doc.status = result.status or "Queued"
    doc.telephony_medium = "Manual" if result.provider == "mock" else result.provider.title()
    doc.medium = doc.telephony_medium
    doc.start_time = now_datetime()
    setattr(doc, "from", get_telephony_settings().get("from_number") or frappe.session.user)
    doc.to = to_number
    doc.reference_doctype = reference_doctype or "CRM Lead"
    doc.reference_docname = reference_docname
    doc.id = result.external_id or f"AUTO-{frappe.generate_hash(length=10).upper()}"
    if hasattr(doc, "custom_call_disposition") and not doc.get("custom_call_disposition"):
        doc.custom_call_disposition = ""
    if result.recording_url:
        doc.recording_url = result.recording_url
    if result.duration is not None:
        doc.duration = result.duration
    doc.flags.ignore_permissions = True
    doc.insert(ignore_permissions=True)
    return doc.name


def _update_call_log(name: str, result: CallResult):
    if not name or not frappe.db.exists("CRM Call Log", name):
        return
    values = {"status": result.status}
    if result.duration is not None:
        values["duration"] = result.duration
    if result.recording_url:
        values["recording_url"] = result.recording_url
    if result.external_id:
        values["id"] = result.external_id
    frappe.db.set_value("CRM Call Log", name, values, update_modified=True)


@frappe.whitelist()
def get_automation_status():
    """Expose safe automation status for UI/admin diagnostics."""
    settings = get_telephony_settings()
    return {
        "enabled": settings["enabled"],
        "provider": settings["provider"],
        "mock_mode": settings["mock_mode"],
        "from_number_configured": bool(settings.get("from_number")),
        "twilio_configured": bool(settings.get("twilio_account_sid") and settings.get("twilio_auth_token")),
        "supported_providers": sorted(SUPPORTED_PROVIDERS),
    }


@frappe.whitelist()
def initiate_outgoing_call(reference_doctype: str = "CRM Lead", reference_docname: str = "", to_number: str | None = None):
    """Initiate an outgoing call and create/update a CRM Call Log.

    Agents can initiate calls for records they can access; Admins can initiate any.
    """
    user = frappe.session.user
    if not (is_admin(user) or is_restricted_agent(user)):
        frappe.throw(_("Not permitted to initiate calls."), frappe.PermissionError)

    if not reference_docname:
        frappe.throw(_("reference_docname is required."))
    if not frappe.db.exists(reference_doctype, reference_docname):
        frappe.throw(_("Reference document not found."))

    # Access check: must have read permission on reference.
    if not frappe.has_permission(reference_doctype, "read", reference_docname):
        frappe.throw(_("Not permitted to access this record."), frappe.PermissionError)

    to_number = (to_number or _resolve_target_phone(reference_doctype, reference_docname) or "").strip()
    if not to_number:
        frappe.throw(_("No phone number found for this record."))

    settings = get_telephony_settings()
    provider = get_provider(settings)
    from_number = (settings.get("from_number") or "").strip() or "0000000000"
    result = provider.initiate_call(
        to_number=to_number,
        from_number=from_number,
        reference_doctype=reference_doctype,
        reference_docname=reference_docname,
    )

    call_log = None
    try:
        call_log = _ensure_call_log(reference_doctype, reference_docname, to_number, result)
    except Exception:
        frappe.logger().warning("[crm_coldcall] failed creating automation call log", exc_info=True)

    if not result.ok:
        if call_log:
            _update_call_log(call_log, result)
        frappe.throw(_("Call initiation failed: {0}").format(result.message or result.status))

    return {
        "ok": True,
        "provider": result.provider,
        "status": result.status,
        "external_id": result.external_id,
        "call_log": call_log,
        "mock_mode": settings.get("mock_mode"),
        "message": result.message,
    }


@frappe.whitelist(allow_guest=True, methods=["POST"])
def telephony_webhook():
    """Webhook endpoint for telephony provider status callbacks.

    This is a foundation endpoint. It validates provider payload shape minimally
    and updates matching CRM Call Log records when external IDs match.
    """
    data = frappe.form_dict.copy()
    # Twilio sends form-encoded fields; support JSON too.
    if not data and frappe.request and frappe.request.data:
        try:
            data = json.loads(frappe.request.data)
        except Exception:
            data = {}

    call_sid = data.get("CallSid") or data.get("call_sid") or data.get("external_id")
    status = (data.get("CallStatus") or data.get("status") or "").replace("-", " ").title()
    duration = data.get("CallDuration") or data.get("duration")
    recording_url = data.get("RecordingUrl") or data.get("recording_url")

    if not call_sid:
        frappe.local.response["http_status_code"] = 400
        return {"ok": False, "message": "Missing call identifier"}

    name = frappe.db.get_value("CRM Call Log", {"id": call_sid}, "name")
    if not name:
        return {"ok": True, "message": "No matching call log"}

    updates = {}
    if status:
        updates["status"] = status
    if duration not in (None, ""):
        try:
            updates["duration"] = float(duration)
        except Exception:
            pass
    if recording_url and str(recording_url).startswith("/private/files/"):
        updates["recording_url"] = recording_url

    if updates:
        frappe.db.set_value("CRM Call Log", name, updates, update_modified=True)
    return {"ok": True, "call_log": name, "updated": updates}
