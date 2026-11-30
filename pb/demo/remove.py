"""Remove a demo organisation made by pb.demo.seed: its records, and the accounts the seed created. Accounts that existed
before are kept, and so is the audit log. Records added later (during a demo) aren't demo-flagged, so removal stops and
lists them unless told to include them. One transaction."""
from pb.audit import audit
from pb.billing import ussd_codes
from pb.db import transaction
from pb.demo import guard
from pb.demo.seed import ACTOR, SeedError, check_database, find_demo
from pb.rbac import engine as rbac
from pb.tenancy import tenants as tenancy
from pb.tenancy.repo import TenantRepo
from pb.text import local_number
from pb.users import delete_account, delete_org_notifications

# table: (kind in the manifest, how to describe a row)
LISTED = {
    "memberships": ("member", lambda r: f"member {r['display_name'] or ''} {local_number(r['user_phone'])} ({r['status']})"),
    "departments": ("department", lambda r: f"department {r['name']}"),
    "member_groups": ("group", lambda r: f"group {r['name']}"),
    "org_contacts": ("contact", lambda r: f"contact {r['name']} {local_number(r['phone'])}"),
    "notices": ("notice", lambda r: f"notice {r['title']}"),
    "reminders": ("reminder", lambda r: f"reminder {r['title']}"),
    "contact_groups": ("contact_group", lambda r: f"contact group {r['name']}"),
}
# every table holding an organisation's records, children first
TABLES = ("contact_group_items", "contact_groups", "group_members", "department_members", "reminders", "notices",
          "org_contacts", "member_groups", "departments", "memberships", "org_profiles", "ussd_code_allocations",
          "tenant_modules", "tenant_settings")


def plan(data):
    """What removing would do, or None if there's no demo organisation."""
    check_database()
    tenant_id = find_demo(data)
    if tenant_id is None:
        return None
    seeded, repo = guard.manifest(tenant_id), TenantRepo(tenant_id)
    added, counts = [], {}
    for table, (kind, describe) in LISTED.items():
        rows = repo.all(table, order="id")
        known = {v for k, v in seeded.get("ids", {}).items() if k.split(":", 1)[0] == kind}
        added += [describe(r) for r in rows if r["id"] not in known]
        counts[table] = len(rows)
    added += [f"USSD code {a['code']}" for a in ussd_codes.allocations(tenant_id, active_only=False)]
    added += [f"role {r['name']}" for r in rbac.roles_for_tenant(tenant_id) if r["tenant_id"] == tenant_id]
    accounts = seeded.get("accounts", [])
    elsewhere = [p for p in accounts if tenancy.phone_uses(p, except_tenant=tenant_id)]
    return {
        "tenant_id": tenant_id, "name": tenancy.tenant(tenant_id)["name"], "counts": counts, "added": added,
        "accounts_deleted": [p for p in accounts if p not in elsewhere],
        "accounts_kept": sorted(set(seeded.get("logins", {}).values()) - set(accounts) | set(elsewhere)),
    }


def remove(data, include_added=False, dry_run=False):
    with transaction(keep=not dry_run):
        found = plan(data)
        if found is None:
            return None
        if found["added"] and not include_added:
            raise SeedError("These weren't created by the seed, so nothing was removed:\n  " + "\n  ".join(found["added"])
                            + "\nRun again with --include-added to remove them with the demo.")
        tenant_id, repo = found["tenant_id"], TenantRepo(found["tenant_id"])
        for allocation in ussd_codes.allocations(tenant_id):
            ussd_codes.release(ACTOR, allocation["id"])
        for table in TABLES:
            repo.delete(table, "1 = 1")
        tenancy.delete_tenant_row(tenant_id)
        for phone in found["accounts_deleted"]:
            delete_account(phone)
        delete_org_notifications(found["accounts_kept"], found["name"])
        audit("demo.remove", tenant_id, ("tenant", tenant_id),
              {"name": found["name"], "records": found["counts"], "accounts_deleted": len(found["accounts_deleted"])},
              actor=ACTOR)
        return found
