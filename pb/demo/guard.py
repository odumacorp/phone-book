"""Demo organisations use made-up numbers that may belong to real people, so nothing is texted to them and no calls are
placed, unless the number is on DEMO_SMS_ALLOWLIST (comma-separated numbers, e.g. your own phones). Blocked messages
are logged instead. Every send goes through pb.messaging or pb.org.reminders, which ask blocked() first.

A message is held back when the recipient isn't on the allowlist and:
- it's sent by or from inside a demo organisation (its reminders, its USSD menu), or
- the recipient is a number the demo organisation uses (a member, a contact, or any number the seed created), or
- the USSD session belongs to an account the seed created ("SMS me my contacts", messages to contacts...).
With no demo organisation in the database this changes nothing. If the check itself fails, nothing is sent.
"""
import json
import os

from flask import g, has_app_context

from pb.config import log
from pb.tenancy import tenants as tenancy
from pb.tenancy.repo import TenantRepo
from pb.text import normalize_phone


def allowlist():
    """Read each time, so changing the setting needs no code change."""
    return {p for p in (normalize_phone(x) for x in os.getenv("DEMO_SMS_ALLOWLIST", "").split(",")) if p}


def manifest(tenant_id):
    """What the seed recorded about a demo organisation (see pb.demo.seed)."""
    row = TenantRepo(tenant_id).one("tenant_settings", "key = ?", ("demo_manifest",))
    try:
        return json.loads(row["value"]) if row else {}
    except ValueError:
        return {}


def _reason(to, tenant_id):
    demos = tenancy.demo_tenants()
    if not demos or to in allowlist():
        return None
    if tenant_id is None and has_app_context():
        tenant_id = g.get("sms_tenant")
    if tenant_id in demos:
        return "sent by a demo organisation"
    owner = g.get("sms_owner") if has_app_context() else None
    for demo_id in demos:
        repo, seeded = TenantRepo(demo_id), manifest(demo_id)
        if (to in seeded.get("numbers", ()) or repo.one("memberships", "user_phone = ?", (to,))
                or repo.one("org_contacts", "phone = ?", (to,))):
            return "a demo organisation's number"
        if owner and owner in seeded.get("accounts", ()):
            return "a demo account's session"
    return None


def blocked(to, tenant_id=None):
    """Why nothing may be texted to (or called at) this number, or None if it may."""
    try:
        return _reason(to, tenant_id)
    except Exception:
        log.exception("demo guard check failed: nothing sent to %s", to)
        return "the demo check failed"


def without_blocked(phones, message, tenant_id=None):
    """The numbers a bulk message may go to; each one held back is logged."""
    from pb.messaging import log_blocked
    allowed = []
    for phone in phones:
        reason = blocked(phone, tenant_id)
        if reason:
            log_blocked(phone, message, reason)
        else:
            allowed.append(phone)
    return allowed
