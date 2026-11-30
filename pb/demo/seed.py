"""Create a demo organisation from a data file (scripts/demo/wandabwa.json), through the same services as the platform
and the app: phone numbers are formatted, permissions checked and the audit log written as for a real organisation.

- One transaction: everything is saved, or nothing. A dry run does the same work and rolls it all back.
- Safe to re-run: what was created is listed in the organisation's "demo_manifest" setting, and only missing records are
  added. Existing records are never updated (the admin's changes during a demo stay).
- Only touches this demo organisation, plus accounts for demo login numbers that don't have one yet. An existing account
  keeps its password and PIN.
- Texts nothing: the reminders are sent in the app only.
"""
import base64
import datetime
import json
import os
import secrets
from collections import Counter

from pb.api.auth import password_error, pin_error, set_password
from pb.db import fetch_all, get_db, transaction
from pb.demo import guard
from pb.migrations import available
from pb.org import content, profile, reminders, structure
from pb.rbac import engine as rbac
from pb.tenancy import tenants as tenancy
from pb.tenancy.repo import TenantRepo
from pb.text import local_number, login_phone, normalize_contact_phone
from pb.users import get_user, set_name, set_pin

ACTOR = rbac.ROOT  # Oduma Corp doing the setup: shown as such in the audit log
DATA_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                         "scripts", "demo", "wandabwa.json")
LOGINS = {  # login in the data file: (environment variable, what it's for)
    "admin": ("DEMO_ADMIN_PHONE", "Firm administrator, web platform"),
    "associate": ("DEMO_ASSOCIATE_PHONE", "Associate, Android app"),
    "conveyancing_client": ("DEMO_CONVEYANCING_CLIENT_PHONE", "Conveyancing client, USSD and app (main demo user)"),
    "litigation_client": ("DEMO_LITIGATION_CLIENT_PHONE", "Litigation client with the hearing reminder"),
    "agent": ("DEMO_AGENT_PHONE", "Agent in Kisumu"),
}
PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alikes: easy to type on a phone


class SeedError(Exception):
    pass


# ---------------------------------------------------------------- data, logins, dates

def load(path=DATA_FILE):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    data["_folder"] = os.path.dirname(os.path.abspath(path))
    return data


def people(data):
    return [dict(p, kind=kind) for kind in ("staff", "agents", "clients") for p in data[kind]]


def made_up_numbers(data):
    """Every number in the data file (+254...)."""
    raw = [b["front_desk"]["phone"] for b in data["branches"] if b.get("front_desk")]
    raw += [d["phone"] for d in data["desks"]]
    raw += [p[k] for p in people(data) for k in ("work", "mobile") if p.get(k)]
    numbers = [normalize_contact_phone(r) for r in raw]
    if None in numbers:
        raise SeedError(f"Not a phone number in the data file: {raw[numbers.index(None)]!r}")
    twice = sorted(n for n, c in Counter(numbers).items() if c > 1)
    if twice:
        raise SeedError(f"These numbers appear twice in the data file: {', '.join(twice)}")
    return numbers


def check_data(data):
    for section in ("branches", "desks", "staff", "agents", "client_groups", "clients", "notices", "reminders"):
        keys = [r["key"] for r in data[section]]
        if len(keys) != len(set(keys)):
            raise SeedError(f"Two entries in \"{section}\" have the same key.")
    keys = [p["key"] for p in people(data)]
    if len(keys) != len(set(keys)):
        raise SeedError("Staff, agents and clients need different keys.")
    staff = {s["key"] for s in data["staff"]}
    branches = {b["key"] for b in data["branches"]}
    groups = {g["key"] for g in data["client_groups"]}
    desks = {d["key"] for d in data["desks"]}
    for c in data["clients"]:
        if c["advocate"] not in staff or c["branch"] not in branches or c["group"] not in groups:
            raise SeedError(f"{c['name']}: unknown advocate, branch or client group.")
    for s in data["staff"]:
        if s["branch"] not in branches or s.get("desk", next(iter(desks))) not in desks:
            raise SeedError(f"{s['name']}: unknown branch or desk.")
    for a in data["agents"]:
        if not a["instructed_by"] or set(a["instructed_by"]) - staff:
            raise SeedError(f"{a['name']}: \"instructed_by\" must name staff.")
    for d in data["desks"]:
        if d["also_seen_by"] != "everyone" and set(d["also_seen_by"]) - groups - {"agents"}:
            raise SeedError(f"{d['name']}: unknown group in \"also_seen_by\".")
    logins = Counter(p["login"] for p in people(data) if p.get("login"))
    if set(logins) != set(LOGINS) or any(c != 1 for c in logins.values()):
        raise SeedError(f"The data file needs exactly one person for each login: {', '.join(LOGINS)}.")
    if sum(1 for s in data["staff"] if s.get("role") == tenancy.SUPER_ADMIN) != 1:
        raise SeedError("Exactly one staff member must have the role org_owner.")
    for p in people(data):
        if not p.get("login") and not p.get("mobile"):
            raise SeedError(f"{p['name']} needs a mobile number.")
    made_up_numbers(data)


def logins_from_env(env=os.environ):
    phones, missing = {}, []
    for login, (variable, _what) in LOGINS.items():
        phone = login_phone(env.get(variable, "").strip())
        if phone:
            phones[login] = phone
        else:
            missing.append(variable)
    if missing:
        raise SeedError("Set these to Kenyan mobile numbers (07..., 01... or +254...): " + ", ".join(missing))
    if len(set(phones.values())) != len(phones):
        raise SeedError("Each demo login needs a different phone number.")
    return phones


def demo_dates(today=None):
    """The dates in notices and reminders, all after the day the seed runs."""
    today = today or datetime.datetime.now(content.EAT).date()

    def first(weekday, from_day):
        return from_day + datetime.timedelta(days=(weekday - from_day.weekday()) % 7)

    closing = datetime.date(today.year, 12, 24)
    if today >= closing:
        closing = datetime.date(today.year + 1, 12, 24)
    return {
        "closing": closing,
        "hearing": first(1, today + datetime.timedelta(days=1)),  # next Tuesday
        "signing": first(3, today + datetime.timedelta(days=3)),  # a Thursday, at least 3 days away
        "hours": first(0, today + datetime.timedelta(days=7)),  # a Monday, at least a week away
    }


def _date_words(dates):
    def words(d):
        return f"{d:%A} {d.day} {d:%B}"
    return {"closing_date": f"{dates['closing'].day} {dates['closing']:%B}", "hearing_date": words(dates["hearing"]),
            "signing_date": words(dates["signing"]), "hours_date": words(dates["hours"])}


# ---------------------------------------------------------------- finding the demo organisation, and checks

def check_database():
    """The schema must already be up to date: the seed never migrates a database."""
    try:
        applied = {r["version"] for r in fetch_all("SELECT version FROM schema_migrations")}
    except Exception as e:
        get_db().rollback()
        raise SeedError(f"This database hasn't been set up by the app yet ({e}).") from None
    pending = [name for version, name in available() if version not in applied]
    if pending:
        raise SeedError("This database has migrations waiting: " + ", ".join(pending)
                        + ". Deploy (or start) the app first; this command never changes the schema.")
    if not rbac.role_by_key("client") or not rbac.role_by_key(tenancy.SUPER_ADMIN):
        raise SeedError("The system roles are missing. Deploy (or start) the app first.")


def find_demo(data):
    """The demo organisation's id, or None."""
    found = [t for t, tag in tenancy.demo_tenants().items() if tag == data["tag"]]
    if len(found) > 1:
        raise SeedError(f"More than one organisation is tagged {data['tag']!r}: {found}. Sort that out by hand.")
    return found[0] if found else None


def _check_numbers(data, logins, tenant_id, seeded):
    numbers = made_up_numbers(data)
    clash = sorted(set(numbers) & set(logins.values()))
    if clash:
        raise SeedError(f"A demo login uses a number from the data file: {', '.join(clash)}")
    if seeded.get("logins") and seeded["logins"] != logins:
        raise SeedError("The demo already exists with other login numbers. Remove it first, then seed again.")
    problems = []
    for number in numbers:
        if number in seeded.get("numbers", ()):
            continue
        uses = tenancy.phone_uses(number, except_tenant=tenant_id or 0)
        if get_user(number):
            uses.insert(0, "an account")
        if uses:
            problems.append(f"  {number} is already {' and '.join(uses)}")
    if problems:
        raise SeedError("Some made-up numbers are already used by real records. Change them in the data file:\n"
                        + "\n".join(problems))


# ---------------------------------------------------------------- the seed

def seed(data, logins, dry_run=False, today=None, default_password=None):
    """default_password (the DEMO_DEFAULT_PASSWORD setting, never written in the code or data file): every member then
    gets an account with it, instead of only the demo logins getting accounts with generated passwords.

    Returns {"tenant_id", "created", "log", "logins", "warnings", "totals", "dates"}. Raises SeedError (nothing saved)."""
    check_data(data)
    check_database()
    if default_password and password_error(default_password, default_password):
        raise SeedError(f"DEMO_DEFAULT_PASSWORD: {password_error(default_password, default_password)}")
    with transaction(keep=not dry_run):
        return _seed(data, logins, demo_dates(today), default_password or None)


def _seed(data, logins, dates, default_password):
    org = data["organisation"]
    created, log, warnings = Counter(), [], []
    tenant_id = find_demo(data)
    if tenant_id is None and tenancy.tenants_named(org["name"]):
        raise SeedError(f"An organisation called {org['name']!r} exists but isn't tagged as this demo. Nothing was changed.")
    seeded = guard.manifest(tenant_id) if tenant_id else {}
    _check_numbers(data, logins, tenant_id, seeded)
    new_org = tenant_id is None
    before = json.dumps(seeded, sort_keys=True)
    seeded.setdefault("ids", {})
    seeded.setdefault("accounts", [])
    seeded["logins"] = dict(logins)
    seeded["numbers"] = sorted(set(seeded.get("numbers", [])) | set(made_up_numbers(data)))
    ids = seeded["ids"]

    def note(kind, what):
        created[kind] += 1
        log.append(f"create {kind}: {what}")

    if new_org:
        tenant_id = tenancy.create_tenant(ACTOR, org["name"], org["edition"], org["plan"])  # status: trial
        note("organisation", f"{org['name']} ({org['edition']} edition, {org['plan']}, pilot, status trial: no billing)")
    repo = TenantRepo(tenant_id)
    if new_org:  # tagged before anything else, so the SMS guard covers everything that follows
        repo.upsert("tenant_settings", ["key"], key="demo", value=data["tag"])
        repo.upsert("tenant_settings", ["key"], key="pilot", value="1")
        tenancy.set_setting(ACTOR, tenant_id, "join_mode", "closed")  # not listed at sign-up
        profile.save(ACTOR, tenant_id, org["profile"])
        if org.get("logo"):
            path = os.path.join(data["_folder"], org["logo"])
            kind = {"webp": "webp", "png": "png", "jpg": "jpeg", "jpeg": "jpeg"}[path.rsplit(".", 1)[-1].lower()]
            with open(path, "rb") as f:
                profile.set_logo(ACTOR, tenant_id, f"data:image/{kind};base64,{base64.b64encode(f.read()).decode()}")

    def once(kind, key, what, make):
        """The id recorded for this data entry; created the first time only."""
        ref = f"{kind}:{key}"
        if ref not in ids:
            ids[ref] = make()
            note(kind, what)
        return ids[ref]

    # offices and practice desks (departments; the desks sit inside the head office)
    branch_dept, desk_dept = {}, {}
    head = data["branches"][0]["key"]
    for b in data["branches"]:
        branch_dept[b["key"]] = once("department", b["key"], b["department"],
                                     lambda: structure.save_department(ACTOR, tenant_id, b["department"]))
    for d in data["desks"]:
        desk_dept[d["key"]] = once("department", f"desk-{d['key']}", d["department"],
                                   lambda: structure.save_department(ACTOR, tenant_id, d["department"], branch_dept[head]))

    def group(key, name, kind):
        return once("group", key, name, lambda: structure.save_group(ACTOR, tenant_id, name, kind))

    staff_group = group("staff", "Staff", "team")
    agent_group = group("agents", "Agents", "team")
    client_group = {g["key"]: group(g["key"], g["name"], "segment") for g in data["client_groups"]}
    names = {s["key"]: s["name"] for s in data["staff"]}
    # an advocate's own group holds their clients and the agents they instruct: those people may see the advocate
    circle_keys = {c["advocate"] for c in data["clients"]} | {k for a in data["agents"] for k in a["instructed_by"]}
    circle = {k: group(f"with-{k}", f"Works with {names[k]}"[:structure.NAME_MAX], "team") for k in sorted(circle_keys)}

    # people
    member = {}

    def add_person(p, role, placements, member_no=None):
        phone = logins[p["login"]] if p.get("login") else login_phone(p["mobile"].replace(" ", ""))
        if not phone:
            raise SeedError(f"{p['name']}: not a Kenyan mobile number: {p.get('mobile')!r}")

        def make():
            membership = tenancy.add_member(ACTOR, tenant_id, phone, p["name"], member_no)
            if role == tenancy.SUPER_ADMIN:
                tenancy.appoint_owner(ACTOR, tenant_id, phone, p["name"])
            else:
                rbac.grant(ACTOR, tenant_id, rbac.user_principal(phone), role, as_platform=True)
            if p.get("title"):
                repo.update("memberships", "id = ?", (membership,), title=p["title"])
            for placement in placements:
                structure.place_member(ACTOR, tenant_id, membership, placement)
            return membership

        member[p["key"]] = once("member", p["key"], f"{p['name']} ({p.get('title') or role})", make)

    for s in data["staff"]:
        dept = desk_dept[s["desk"]] if s.get("desk") else branch_dept[s["branch"]]
        add_person(s, s.get("role", "member"), [f"d:{dept}", f"g:{staff_group}"])
    for a in data["agents"]:  # no agent role exists for organisations: members of the Agents group (and in no office)
        add_person(a, "member", [f"g:{agent_group}"] + [f"g:{circle[k]}" for k in a["instructed_by"]])
    for c in data["clients"]:
        add_person(c, "client", [f"d:{branch_dept[c['branch']]}", f"g:{client_group[c['group']]}", f"g:{circle[c['advocate']]}"],
                   member_no=c["file_ref"])

    # accounts for the demo logins (before the reminders, so they get them in the app)
    def new_account(person, phone, password):
        pin = f"{secrets.randbelow(10000):04d}"
        while len(set(pin)) < 3 or pin in "0123456789" or pin in "9876543210":
            pin = f"{secrets.randbelow(10000):04d}"
        assert not password_error(password, password) and not pin_error(pin, pin)
        set_pin(phone, pin)
        set_password(phone, password)
        set_name(phone, person["name"])
        seeded["accounts"].append(phone)
        note("account", f"{person['name']} ({local_number(phone)})")
        return pin

    accounts = []
    for p in sorted((p for p in people(data) if p.get("login")), key=lambda p: list(LOGINS).index(p["login"])):
        phone = logins[p["login"]]
        entry = {"login": p["login"], "what": LOGINS[p["login"]][1], "name": p["name"], "phone": phone, "password": None, "pin": None}
        user = get_user(phone, fresh=True)
        if phone in seeded["accounts"]:
            entry["status"] = "created by an earlier run (password and PIN unchanged, not shown again)"
        elif user:
            entry["status"] = "existing account: password and PIN unchanged"
            if not user["password_hash"]:
                warnings.append(f"{local_number(phone)} has no app password yet: use Forgot password to set one.")
            if user["disabled"]:
                warnings.append(f"{local_number(phone)} is turned off, so it can't log in.")
        else:
            password = default_password or "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(12))
            entry.update(status="new account", password=password, pin=new_account(p, phone, password))
        if any(o["tenant_id"] != tenant_id for o in content.my_organisations(phone)):
            warnings.append(f"{local_number(phone)} is also in another organisation: USSD will ask which one to open.")
        accounts.append(entry)

    if default_password:  # everyone else can log in to the app too; their PINs are random (Change USSD PIN in the app)
        for p in (p for p in people(data) if not p.get("login")):
            phone = login_phone(p["mobile"].replace(" ", ""))
            if phone not in seeded["accounts"] and not get_user(phone, fresh=True):
                new_account(p, phone, default_password)

    # the directory: every contact says exactly who may see it ("" would mean everyone, clients and agents included)
    contact_ids = []

    def contact(key, name, phone, title, category, tags):
        if not tags:
            raise SeedError(f"{name} has nobody who can see it.")
        form = {"name": name, "phone": phone.replace(" ", ""), "title": title, "group_name": category,
                "audience": tags, "audience_mode": "some"}
        contact_ids.append(once("contact", key, f"{name} {phone}",
                                lambda: content.save_contact(ACTOR, tenant_id, form, False)))

    staff_tag = f"g:{staff_group}"
    for d in data["desks"]:
        seen_by = ["agents", *client_group] if d["also_seen_by"] == "everyone" else d["also_seen_by"]
        tags = [staff_tag] + [f"g:{agent_group if k == 'agents' else client_group[k]}" for k in seen_by]
        contact(f"desk-{d['key']}", d["name"], d["phone"], d["title"], "Practice desks", tags)
    for b in data["branches"]:  # the head office has no extra front desk: Reception is it
        if b.get("front_desk"):
            f = b["front_desk"]
            # staff, and the people placed in that office (its clients; agents are in no office)
            contact(f"front-{b['key']}", f["name"], f["phone"], f["title"], "Offices", [staff_tag, f"d:{branch_dept[b['key']]}"])
    for s in data["staff"]:  # the work number only: personal mobiles never go in the directory
        tags = [staff_tag] + ([f"g:{circle[s['key']]}"] if s["key"] in circle else [])
        contact(s["key"], s["name"], s["work"], s["title"], "Our people", tags)
    for a in data["agents"]:
        contact(a["key"], a["name"], a["work"], a["title"], "Agents", [staff_tag])
    if new_org:
        content.set_contact_order(ACTOR, tenant_id, False, contact_ids)

    # notices and reminders
    words = _date_words(dates)

    def audience(spec):
        if spec == "everyone":
            return []
        kind, _, key = spec.partition(":")
        if kind == "branch":
            return [f"d:{branch_dept[key]}"]
        if kind == "clients":
            return [f"g:{client_group[key]}"]
        if kind == "client":
            return [f"m:{member[key]}"]
        raise SeedError(f"Unknown notice audience: {spec}")

    def notice(key, title, body, tags, pinned, expires):
        form = {"title": title, "body": body, "audience": tags, "audience_mode": "some" if tags else "everyone",
                "pinned": "1" if pinned else ""}
        if expires.startswith("days:"):
            form["expires_mode"] = expires[5:]
        else:
            form.update(expires_mode="date", expires_date=dates[expires].isoformat())
        return once("notice", key, title, lambda: content.save_notice(ACTOR, tenant_id, form))

    for n in data["notices"]:
        notice(n["key"], n["title"], n["body"].format(**words), audience(n["audience"]), n.get("pinned"), n["expires"])
    for r in data["reminders"]:
        # Reminders arrive in the app. A notice only this client can see puts the same words on USSD and in the preview.
        body, to = r["body"].format(**words), [f"m:{member[r['client']]}"]
        notice_id = notice(f"reminder-{r['key']}", r["title"], body, to, False, r["when"])
        once("reminder", r["key"], r["title"], lambda: reminders.create(ACTOR, tenant_id, {
            "title": r["title"], "body": body, "channels": "app", "audience": to, "when": "now", "notice_id": str(notice_id)}))

    from pb.demo import welcome
    link = welcome.token_of(tenant_id)
    if not link:  # the private welcome page to give the organisation
        link = secrets.token_urlsafe(16)
        repo.upsert("tenant_settings", ["key"], key=welcome.SETTING, value=link)
        note("welcome link", "private page for the organisation")

    if json.dumps(seeded, sort_keys=True) != before:
        repo.upsert("tenant_settings", ["key"], key="demo_manifest", value=json.dumps(seeded, sort_keys=True))
    totals = {
        "offices": len(data["branches"]), "practice desks": len(data["desks"]), "staff": len(data["staff"]),
        "agents": len(data["agents"]), "clients": len(data["clients"]),
        "members": repo.count("memberships", "status = 'active'"), "departments": repo.count("departments"),
        "groups": repo.count("member_groups"), "contacts": repo.count("org_contacts", content.LIVE),
        "notices": repo.count("notices", content.LIVE), "reminders": repo.count("reminders"),
    }
    return {"tenant_id": tenant_id, "created": dict(created), "log": log, "logins": accounts, "warnings": warnings,
            "totals": totals, "dates": dates, "link": f"/welcome/{link}"}
