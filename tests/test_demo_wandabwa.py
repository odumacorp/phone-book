"""The Wandabwa Advocates demo: seeding, who sees what (through the USSD handler's and the app's own code), screen
sizes, the SMS and call block, and removal."""
import datetime
import json
import re

import pytest

import app as app_module
from conftest import auth, csrf_of, login_ussd, sms_targets
from pb import messaging
from pb.audit import audit_entries
from pb.config import DATABASE_URL, NAV, USSD_MAX_LEN
from pb.db import fetch_all, fetch_one
from pb.demo import guard, remove as demo_remove, seed as demo
from pb.org import content, reminders
from pb.org.provided import provided_contacts
from pb.rbac import engine as rbac
from pb.tenancy import tenants as tenancy
from pb.tenancy.repo import TenantRepo
from pb.text import local_number, login_phone, normalize_contact_phone, plain_text
from pb.ussd import orgs as ussd_orgs, screens as ussd_screens

LOGIN_PHONES = {"admin": "+254711000101", "associate": "+254711000102", "conveyancing_client": "+254711000103",
                "litigation_client": "+254711000104", "agent": "+254711000105"}
DATA = demo.load()
CONVEYANCING = LOGIN_PHONES["conveyancing_client"]


def run_seed(**kwargs):
    with app_module.app.app_context():
        return demo.seed(DATA, dict(LOGIN_PHONES), **kwargs)


@pytest.fixture
def seeded():
    return run_seed()


def credentials(result, login):
    return next(e for e in result["logins"] if e["login"] == login)


def row_counts():
    with app_module.app.app_context():
        query = ("SELECT tablename AS name FROM pg_tables WHERE schemaname = 'public'" if DATABASE_URL
                 else "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
        tables = sorted(r["name"] for r in fetch_all(query))
        return {t: fetch_one(f"SELECT COUNT(*) AS n FROM {t}")["n"] for t in tables}


def phone_of(person):
    return LOGIN_PHONES[person["login"]] if person.get("login") else login_phone(person["mobile"].replace(" ", ""))


def number(raw):
    return normalize_contact_phone(raw.replace(" ", ""))


def expected_numbers(person, kind):
    """Section 6 of the brief, worked out from the data file independently of the seed's audiences."""
    staff = {s["key"]: s for s in DATA["staff"]}
    desks = {d["key"]: d for d in DATA["desks"]}
    if kind == "clients":
        group_desk = {g["key"]: g["key"] for g in DATA["client_groups"]}
        numbers = {desks["reception"]["phone"], desks[group_desk[person["group"]]]["phone"], staff[person["advocate"]]["work"]}
        branch = next(b for b in DATA["branches"] if b["key"] == person["branch"])
        if branch.get("front_desk"):  # Reception is the head office's front desk
            numbers.add(branch["front_desk"]["phone"])
    elif kind == "agents":
        numbers = {desks["reception"]["phone"], desks["litigation"]["phone"]} | {staff[k]["work"] for k in person["instructed_by"]}
    else:
        numbers = {d["phone"] for d in DATA["desks"]} | {b["front_desk"]["phone"] for b in DATA["branches"] if b.get("front_desk")}
        numbers |= {s["work"] for s in DATA["staff"]} | {a["work"] for a in DATA["agents"]}
    return {number(n) for n in numbers}


def private_mobiles():
    return {phone_of(p) for p in demo.people(DATA)}


def mentions(text, phone):
    return phone in text or local_number(phone) in text


def crawl(show, start=(), limit=3000):
    """Every screen reachable by choosing the numbered options (and 98). show(path) -> screen text."""
    seen, todo, screens = set(), [tuple(start)], {}
    while todo:
        path = todo.pop()
        text = show(list(path))
        screens[path] = text
        assert len(screens) < limit
        if text.startswith("END ") or text in seen:
            continue
        seen.add(text)
        body = text[4:].replace(NAV, "")
        for choice in re.findall(r"^(\d{1,2})\. ", body, re.MULTILINE):
            if len(path) < 9:
                todo.append(path + (choice,))
    return screens


# ---------------------------------------------------------------- seeding

def test_seeding_twice_changes_nothing(seeded):
    first = row_counts()
    again = run_seed()
    assert again["created"] == {} and row_counts() == first
    assert all(e["password"] is None and e["pin"] is None for e in again["logins"])  # shown once
    assert seeded["totals"] == again["totals"]
    assert {k: seeded["totals"][k] for k in ("offices", "practice desks", "staff", "agents", "clients")} == \
        {"offices": 9, "practice desks": 10, "staff": 28, "agents": 6, "clients": 24}


def test_organisation_is_a_pilot_demo_not_listed_at_sign_up(seeded, client):
    with app_module.app.app_context():
        t = tenancy.tenant(seeded["tenant_id"])
        assert (t["name"], t["edition"], t["plan_key"], t["status"]) == \
            ("Wandabwa Advocates (Demo)", "legal", "enterprise_standard", "trial")
        assert tenancy.demo_tenants() == {t["id"]: "wandabwa-demo"}
        assert tenancy.get_setting(t["id"], "join_mode") == "closed"
    assert client.get("/api/orgs/public").get_json()["orgs"] == []


def test_dry_run_saves_nothing():
    before = row_counts()
    result = run_seed(dry_run=True)
    assert result["created"]["member"] == 58 and result["log"]
    assert row_counts() == before


def test_a_failure_part_way_saves_nothing(monkeypatch):
    before = row_counts()

    def broken(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(reminders, "create", broken)  # the last step
    with pytest.raises(RuntimeError, match="boom"):
        run_seed()
    assert row_counts() == before


def test_a_made_up_number_that_is_really_in_use_stops_the_seed(register):
    register(phone=DATA["clients"][5]["mobile"].replace(" ", ""))
    before = row_counts()
    with pytest.raises(demo.SeedError, match="already an account"):
        run_seed()
    assert row_counts() == before


def test_an_organisation_with_the_same_name_is_left_alone(ctx):
    tenancy.create_tenant(rbac.ROOT, "Wandabwa Advocates (Demo)", "legal", "enterprise_standard")
    with pytest.raises(demo.SeedError, match="isn't tagged"):
        run_seed()


def test_existing_account_keeps_its_password_and_survives_removal(register, client):
    register(phone="0711000103", pin="4821", password="my-own-password", name="Real Me")
    with app_module.app.app_context():
        before = dict(fetch_one("SELECT * FROM users WHERE phone = ?", (CONVEYANCING,)))
    result = run_seed()
    assert credentials(result, "conveyancing_client")["password"] is None
    with app_module.app.app_context():
        assert dict(fetch_one("SELECT * FROM users WHERE phone = ?", (CONVEYANCING,))) == before
        done = demo_remove.remove(DATA)
        assert CONVEYANCING in done["accounts_kept"]
        assert fetch_one("SELECT * FROM users WHERE phone = ?", (CONVEYANCING,))
        assert not fetch_one("SELECT 1 AS x FROM users WHERE phone = ?", (LOGIN_PHONES["agent"],))
        assert not fetch_all("SELECT 1 AS x FROM notifications WHERE owner = ? AND kind = 'org'", (CONVEYANCING,))


def test_generated_logins_work(seeded, client, dial):
    c = credentials(seeded, "conveyancing_client")
    assert client.post("/api/login", json={"login": c["phone"], "password": c["password"]}).status_code == 200
    assert "My organisations" in login_ussd(dial, c["phone"], phone=c["phone"], pin=c["pin"]).last
    admin = credentials(seeded, "admin")
    token = csrf_of(client)
    resp = client.post("/platform/login", data={"csrf": token, "email": admin["phone"], "password": admin["password"]})
    assert resp.status_code == 302 and "error" not in resp.headers["Location"]
    assert client.get(f"/platform/org/{seeded['tenant_id']}/audit").status_code == 200


def test_dates_are_never_in_the_past():
    for today in (datetime.date(2026, 11, 30), datetime.date(2026, 12, 1), datetime.date(2026, 12, 24), datetime.date(2026, 12, 31)):
        dates = demo.demo_dates(today)
        assert all(d > today for d in dates.values()), (today, dates)
        assert dates["hearing"].weekday() == 1 and (dates["hearing"] - today).days <= 7
    assert demo.demo_dates(datetime.date(2026, 11, 30))["closing"] == datetime.date(2026, 12, 24)
    assert demo.demo_dates(datetime.date(2026, 12, 24))["closing"] == datetime.date(2027, 12, 24)


# ---------------------------------------------------------------- who sees what

def test_everyone_sees_exactly_their_contacts(seeded):
    """pb.org.content.visible_contacts is what both the USSD menu and the app API show."""
    t = seeded["tenant_id"]
    with app_module.app.app_context():
        for person in demo.people(DATA):
            phone = phone_of(person)
            seen = {c["phone"] for c in content.visible_contacts(t, phone, emergency=False)}
            assert seen == expected_numbers(person, person["kind"]), person["name"]
            assert content.visible_contacts(t, phone, emergency=True) == []
            assert provided_contacts(phone) == []  # nothing is pushed into anyone's own contact list
        assert not [c for c in content.contacts(t) if not c["audience"]]  # none is open to "everyone"


def test_conveyancing_client_on_ussd_sees_only_their_four_contacts(seeded, dial):
    c = credentials(seeded, "conveyancing_client")

    def show(path):
        session = login_ussd(dial, c["phone"], phone=c["phone"], pin=c["pin"])
        for value in ["3", "2", *path]:
            session.send(value)
        return session.last
    first = show([])
    names = re.findall(r"^\d\. (.+?) (0\d{9}|0\d[\d ]+)$", first, re.MULTILINE)
    assert [n for n, _ in names] == ["Reception", "Conveyancing", "Mombasa desk", "Brian Kamau"], first
    assert "98." not in first
    person = next(p for p in DATA["clients"] if p.get("login") == "conveyancing_client")
    details = [show([str(i)]) for i in range(1, 5)]
    found = {p for p in expected_numbers(person, "clients") if any(p in d for d in details)}
    assert found == expected_numbers(person, "clients")
    everything = "\n".join(details + [first])
    for other in demo.people(DATA):
        assert phone_of(other) == c["phone"] or not mentions(everything, phone_of(other))
    assert "Brian Kamau (Associate)" in details[3]


def test_conveyancing_client_in_the_app_sees_only_their_four_contacts(seeded, client):
    c = credentials(seeded, "conveyancing_client")
    token = client.post("/api/login", json={"login": c["phone"], "password": c["password"]}).get_json()["token"]
    org = client.get(f"/api/orgs/{seeded['tenant_id']}", headers=auth(token)).get_json()
    assert [x["name"] for x in org["contacts"]] == ["Reception", "Conveyancing", "Mombasa desk", "Brian Kamau"]
    assert org["emergency"] == []
    assert {n["title"] for n in org["notices"]} == {"Offices close early 24 Dec", "New Mombasa office hours",
                                                    "Documents to bring to sign", "Signing appointment"}
    assert org["notices"][0]["pinned"] and org["notices"][0]["body"] == "Our offices close at 1 pm on 24 December."
    assert client.get("/api/contacts", headers=auth(token)).get_json()["contacts"] == []
    inbox = client.get("/api/notifications", headers=auth(token)).get_json()
    assert [n["title"] for n in inbox["notifications"] if n["kind"] == "org"] == ["Wandabwa Advocates (Demo): Signing appointment"]


def test_notices_reach_the_right_people(seeded):
    t = seeded["tenant_id"]
    with app_module.app.app_context():
        for person in demo.people(DATA):
            titles = {n["title"] for n in content.visible_notices(t, phone_of(person))}
            assert "Offices close early 24 Dec" in titles, person["name"]
            assert ("New Mombasa office hours" in titles) == (person.get("branch") == "mombasa"), person["name"]
            assert ("Documents to bring to sign" in titles) == (person.get("group") == "conveyancing"), person["name"]
            assert ("Your hearing" in titles) == (person["key"] == "litigation1"), person["name"]
            assert ("Signing appointment" in titles) == (person["key"] == "conveyancing1"), person["name"]
        hearing = demo.demo_dates()["hearing"]
        body = next(n["body"] for n in content.visible_notices(t, LOGIN_PHONES["litigation_client"]) if n["title"] == "Your hearing")
        assert body == f"Your hearing is on Tuesday {hearing.day} {hearing:%B} at 9 am. Please bring your ID."


def test_private_numbers_never_reach_clients_or_agents(seeded, client, dial):
    t, mobiles = seeded["tenant_id"], private_mobiles()
    with app_module.app.app_context():
        assert not mobiles & {c["phone"] for c in content.contacts(t)}  # no mobile is in the directory at all
        notices = " ".join(f"{n['title']} {n['body']}" for n in content.notices(t))
        assert not any(mentions(notices, m) for m in mobiles)
    # the app: every response a client or the agent gets
    for login in ("conveyancing_client", "litigation_client", "agent"):
        c = credentials(seeded, login)
        token = client.post("/api/login", json={"login": c["phone"], "password": c["password"]}).get_json()["token"]
        for url in (f"/api/orgs/{t}", "/api/orgs", "/api/me", "/api/contacts", "/api/notifications"):
            text = json.dumps(client.get(url, headers=auth(token)).get_json())
            leaked = [m for m in mobiles - {c["phone"]} if mentions(text, m)]
            assert not leaked, (login, url, leaked)
    # USSD: every screen of the organisation menu, for every client and agent
    with app_module.app.test_request_context():
        for person in (p for p in demo.people(DATA) if p["kind"] != "staff"):
            phone = phone_of(person)
            org = {"tenant_id": t, "name": DATA["organisation"]["name"]}
            screens = crawl(lambda path: ussd_orgs.org_menu(org, phone, phone, path, ussd_orgs.preview_contact_menu, simulate=True))
            text = "\n".join(screens.values())
            assert not [m for m in mobiles - {phone} if mentions(text, m)], person["name"]
            shown = {n for n in expected_numbers(DATA["staff"][0], "staff") if mentions(text, n)}
            assert shown == expected_numbers(person, person["kind"]), person["name"]


# ---------------------------------------------------------------- screen sizes

@pytest.fixture
def no_cut_screens(monkeypatch):
    """screen() and con() cut long text to fit, so a length check alone proves nothing: record anything cut."""
    cut, original = [], ussd_screens.screen

    def checked(message):
        if len(plain_text(message)) > USSD_MAX_LEN - 4 - len(NAV) - 1:
            cut.append(message)
        return original(message)
    monkeypatch.setattr(ussd_orgs, "screen", checked)
    return cut


def test_every_organisation_screen_fits_for_every_member(seeded, no_cut_screens, fake_sms):
    t = seeded["tenant_id"]
    org = {"tenant_id": t, "name": DATA["organisation"]["name"]}
    total = 0
    with app_module.app.test_request_context():
        for person in demo.people(DATA):
            phone = phone_of(person)
            screens = crawl(lambda path: ussd_orgs.org_menu(org, phone, phone, path, ussd_orgs.preview_contact_menu, simulate=True))
            for text in screens.values():
                assert len(text) - 4 <= 182 and "Invalid choice" not in text, (person["name"], text)
            assert screens[()].startswith("CON Wandabwa Advocates (Demo)\n")  # the full name
            total += len(screens)
    assert not no_cut_screens, no_cut_screens[:3]
    assert total > 1000


def test_whole_ussd_journey_fits_for_the_demo_logins(seeded, dial, fake_sms, no_cut_screens, monkeypatch):
    for login in ("conveyancing_client", "litigation_client", "agent"):
        c = credentials(seeded, login)

        def show(path):
            session = login_ussd(dial, c["phone"], phone=c["phone"], pin=c["pin"])  # send() asserts <= 182
            for value in ["3", *path]:
                session.send(value)
            return session.last
        screens = crawl(show, limit=200)
        assert len(screens) > 10
    assert not no_cut_screens, no_cut_screens[:3]


# ---------------------------------------------------------------- the demo story

def test_changing_the_desk_number_shows_on_ussd_and_in_the_audit_log(seeded, client, dial):
    t, admin, c = seeded["tenant_id"], credentials(seeded, "admin"), credentials(seeded, "conveyancing_client")
    with app_module.app.app_context():
        desk = next(x for x in content.contacts(t) if x["name"] == "Conveyancing")
    client.post("/platform/login", data={"csrf": csrf_of(client), "email": admin["phone"], "password": admin["password"]})
    csrf = csrf_of(client, f"/platform/org/{t}/contacts")
    page = client.get(f"/platform/org/{t}/contacts?edit={desk['id']}").get_data(as_text=True)
    ticked = re.findall(r'name="audience" value="([^"]+)" checked', page)
    assert sorted(ticked) == json.loads(desk["audience"])  # the edit form keeps who can see it
    client.post(f"/platform/org/{t}/contacts", data={
        "csrf": csrf, "contact_id": desk["id"], "name": desk["name"], "phone": "0700 550 999", "title": desk["title"],
        "group_name": desk["group_name"], "audience_mode": "some", "audience": ticked})
    s = login_ussd(dial, c["phone"], phone=c["phone"], pin=c["pin"])
    s.send("3")
    assert "Conveyancing 0700550999" in s.send("2")
    log_page = client.get(f"/platform/org/{t}/audit").get_data(as_text=True)
    assert f"Phone: {local_number(desk['phone'])} → 0700550999" in log_page and "Beatrice Njoroge" in log_page


def test_preview_as_the_conveyancing_client(seeded, client):
    t, admin = seeded["tenant_id"], credentials(seeded, "admin")
    client.post("/platform/login", data={"csrf": csrf_of(client), "email": admin["phone"], "password": admin["password"]})
    with app_module.app.app_context():
        person = TenantRepo(t).one("memberships", "user_phone = ?", (CONVEYANCING,))["id"]
    page = client.get(f"/platform/org/{t}/preview?person={person}").get_data(as_text=True)
    assert "Signing appointment" in page and "Brian Kamau" in page and "Samuel Otieno" not in page.split('class="app-phone"')[1]
    screen = client.post(f"/platform/org/{t}/preview/ussd", json={"inputs": ["2"], "person": person},
                         headers={"X-CSRF-Token": csrf_of(client, f"/platform/org/{t}/preview")}).get_json()["screen"]
    assert "Mombasa desk" in screen and "Banking" not in screen


def test_editing_a_personal_notice_keeps_it_personal(seeded, client):
    t, admin = seeded["tenant_id"], credentials(seeded, "admin")
    client.post("/platform/login", data={"csrf": csrf_of(client), "email": admin["phone"], "password": admin["password"]})
    with app_module.app.app_context():
        notice = next(n for n in content.notices(t) if n["title"] == "Your hearing")
    page = client.get(f"/platform/org/{t}/notices?edit={notice['id']}").get_data(as_text=True)
    ticked = re.findall(r'name="audience" value="([^"]+)" checked', page)
    assert ticked == json.loads(notice["audience"]) and "George Ouma" in page
    form = {"csrf": csrf_of(client, f"/platform/org/{t}/notices"), "notice_id": notice["id"], "title": notice["title"],
            "body": "Changed.", "audience_mode": "some", "audience": ticked}
    client.post(f"/platform/org/{t}/notices", data=form)
    client.post(f"/platform/org/{t}/notices", data={**form, "body": "Open to all?", "audience": []})  # nobody ticked
    with app_module.app.app_context():
        after = content.notice(t, notice["id"])
        assert (after["body"], after["audience"]) == ("Changed.", notice["audience"])
    client.post(f"/platform/org/{t}/notices", data={**form, "audience_mode": "everyone", "audience": []})  # on purpose
    with app_module.app.app_context():
        assert content.notice(t, notice["id"])["audience"] == ""


# ---------------------------------------------------------------- the SMS and call block

STRANGER = "+254722999999"  # a real person outside the demo


def send(to):
    with app_module.app.test_request_context():
        messaging.send_sms_async(to, "hello")


def test_sms_to_demo_numbers_is_blocked_unless_allowlisted(seeded, fake_sms, monkeypatch):
    monkeypatch.setenv("DEMO_SMS_ALLOWLIST", "0711000103")
    made_up = demo.made_up_numbers(DATA)
    for phone in [*made_up, *LOGIN_PHONES.values()]:
        send(phone)
    send(STRANGER)
    received = {to for to, _m in fake_sms.wait(2)}
    assert received == {CONVEYANCING, STRANGER}
    fake_sms.sent.clear()
    monkeypatch.setenv("DEMO_SMS_ALLOWLIST", "")
    send(CONVEYANCING)
    assert fake_sms.wait(1, timeout=0.3) == []


def test_without_a_demo_nothing_is_blocked(fake_sms):
    send(demo.made_up_numbers(DATA)[0])
    assert len(fake_sms.wait(1)) == 1


def test_if_the_check_fails_nothing_is_sent(fake_sms, monkeypatch):
    monkeypatch.setattr(tenancy, "demo_tenants", lambda: 1 / 0)
    send(STRANGER)
    assert fake_sms.wait(1, timeout=0.3) == []


def test_reminder_sms_from_the_demo_goes_only_to_the_allowlist(seeded, fake_sms, monkeypatch):
    t = seeded["tenant_id"]
    monkeypatch.setenv("DEMO_SMS_ALLOWLIST", CONVEYANCING)
    with app_module.app.test_request_context():
        rid = reminders.create(rbac.ROOT, t, {"title": "Test", "body": "To everyone", "channels": "sms", "when": "now"})
        row = reminders.reminder(t, rid)
        assert row["sms_sent"] == 1 and "held back" in row["note"]
    assert [to for to, _m in fake_sms.wait(1)] == [CONVEYANCING]


@pytest.mark.parametrize("allowed", [False, True])
def test_ussd_texts_from_the_demo_follow_the_allowlist(seeded, dial, fake_sms, monkeypatch, allowed):
    """SMS me my contacts, SMS me this notice, Copy number and Send SMS, as the demo user."""
    c = credentials(seeded, "conveyancing_client")
    monkeypatch.setenv("DEMO_SMS_ALLOWLIST", c["phone"] if allowed else "")
    for path in (["3", "1", "1", "1"], ["3", "2", "1", "3"], ["3", "2", "1", "2", "1"], ["4", "Pal", "0722999999"], ["7"]):
        s = login_ussd(dial, c["phone"], phone=c["phone"], pin=c["pin"])
        for value in path:
            s.send(value)
    got = fake_sms.wait(3, timeout=1)
    recipients = {to for to, _m in got}
    # allowlisted: texts to their own phone arrive; the demo desk's number is never texted
    assert recipients == ({c["phone"]} if allowed else set())
    assert not allowed or len(got) == 3  # the notice, the copied number, and "SMS me my contacts"


def test_a_stranger_logged_in_as_a_demo_user_is_not_texted(seeded, dial, fake_sms):
    c = credentials(seeded, "conveyancing_client")
    s = login_ussd(dial, STRANGER, phone=c["phone"], pin=c["pin"])
    for value in ["3", "2", "1", "3"]:  # Copy number: texts the phone in use
        s.send(value)
    assert fake_sms.wait(1, timeout=0.5) == []


def test_calls_to_demo_numbers_are_blocked(seeded, client, monkeypatch):
    calls = []

    class Voice:
        def call(self, **kwargs):
            calls.append(kwargs)
    monkeypatch.setattr(messaging, "voice", Voice())
    desk = number(DATA["desks"][0]["phone"])
    with app_module.app.test_request_context():
        messaging.start_call_async(STRANGER, desk)
        messaging.start_call_async(desk)
    from pb.contacts import save_pending_call
    with app_module.app.test_request_context():
        save_pending_call(STRANGER, desk)
    xml = client.post("/voice", data={"isActive": "1", "callerNumber": STRANGER}).get_data(as_text=True)
    assert "<Dial" not in xml and not calls


def test_blocked_codes_are_not_written_to_the_log(seeded, monkeypatch):
    lines = []
    monkeypatch.setattr(messaging.log, "info", lambda message, *args: lines.append(message % args))
    with app_module.app.test_request_context():
        messaging.send_sms_async(CONVEYANCING, "Your Remote Phonebook code is 482913. Never share it.")
    assert "not sent" in lines[0] and "482913" not in lines[0]


# ---------------------------------------------------------------- removal

def test_removal_leaves_other_organisations_and_the_audit_log(register):
    register(phone="0712345678")
    with app_module.app.test_request_context():
        other = tenancy.create_tenant(rbac.ROOT, "Other firm", "legal", "enterprise_standard")
        tenancy.appoint_owner(rbac.ROOT, other, "0712345678", "Asha")
        content.save_contact(rbac.ROOT, other, {"name": "Their desk", "phone": "0720111222"}, False)
    before = row_counts()
    result = run_seed()
    with app_module.app.app_context():
        assert demo_remove.remove(DATA, dry_run=True)["tenant_id"] == result["tenant_id"]
        assert demo_remove.plan(DATA)
        demo_remove.remove(DATA)
        assert demo_remove.plan(DATA) is None
        assert audit_entries(tenant_id=result["tenant_id"], action="demo.remove")
    after = row_counts()
    assert {k: v for k, v in after.items() if k != "audit_log" and v != before[k]} == {}
    assert after["audit_log"] > before["audit_log"]
    assert run_seed()["created"]["member"] == 58  # and it can be seeded again


def test_removal_stops_at_records_added_during_the_demo(seeded):
    with app_module.app.test_request_context():
        content.save_notice(rbac.ROOT, seeded["tenant_id"], {"title": "Added live", "body": "Hi"})
        with pytest.raises(demo.SeedError, match="notice Added live"):
            demo_remove.remove(DATA)
        assert demo_remove.plan(DATA)["counts"]["memberships"] == 58
        demo_remove.remove(DATA, include_added=True)
        assert demo_remove.plan(DATA) is None


# ---------------------------------------------------------------- the welcome link

def test_welcome_link_shows_no_credentials_and_ends_with_the_demo(seeded, client):
    page = client.get(seeded["link"])
    text = page.get_data(as_text=True)
    assert page.status_code == 200 and "Wandabwa Advocates (Demo)" in text
    assert page.headers["X-Robots-Tag"] == "noindex, nofollow" and page.headers["Cache-Control"] == "no-store"
    for e in seeded["logins"]:
        assert not mentions(text, e["phone"]) and e["password"] not in text
    for link in ("/platform/", "/app", "/simulator", "/android"):
        assert f'href="{link}"' in text
    assert run_seed()["link"] == seeded["link"]  # a re-run keeps the same address
    assert client.get("/welcome/not-the-token").status_code == 404
    with app_module.app.app_context():
        demo_remove.remove(DATA)
    assert client.get(seeded["link"]).status_code == 404


# ---------------------------------------------------------------- one shared password, and the simulator

def test_a_default_password_gives_every_member_an_account(client):
    result = run_seed(default_password="Shared-pass-77")
    assert result["created"]["account"] == 58
    for person in demo.people(DATA):
        resp = client.post("/api/login", json={"login": phone_of(person), "password": "Shared-pass-77"})
        assert resp.status_code == 200, person["name"]
    assert credentials(result, "agent")["password"] == "Shared-pass-77"
    assert run_seed(default_password="Shared-pass-77")["created"] == {}
    with app_module.app.app_context():
        demo_remove.remove(DATA)
        assert fetch_one("SELECT COUNT(*) AS n FROM users")["n"] == 0


def test_default_password_leaves_existing_accounts_alone(register, client):
    register(phone="0711000103", password="my-own-password")
    run_seed(default_password="Shared-pass-77")
    assert client.post("/api/login", json={"login": CONVEYANCING, "password": "my-own-password"}).status_code == 200


def test_a_weak_default_password_is_refused():
    with pytest.raises(demo.SeedError, match="DEMO_DEFAULT_PASSWORD"):
        run_seed(default_password="short")


def simulate(client, token, *inputs, session="abcdef123456"):
    return client.post("/api/ussd/simulate", json={"session": session, "inputs": list(inputs)}, headers=auth(token))


def test_simulator_runs_the_real_menu_for_your_own_number(seeded, client):
    c = credentials(seeded, "conveyancing_client")
    token = client.post("/api/login", json={"login": c["phone"], "password": c["password"]}).get_json()["token"]
    assert client.get("/simulator").status_code == 200
    assert "Enter your phone number" in simulate(client, token).get_json()["screen"]
    own = local_number(c["phone"])
    assert "Enter your PIN" in simulate(client, token, own).get_json()["screen"]
    screen = simulate(client, token, own, c["pin"], "3", "2").get_json()["screen"]
    assert "Mombasa desk 0700550001" in screen and "Brian Kamau" in screen


def test_simulator_needs_a_login_and_refuses_other_numbers(seeded, client):
    assert client.post("/api/ussd/simulate", json={"session": "abcdef123456", "inputs": []}).status_code == 401
    c, other = credentials(seeded, "agent"), credentials(seeded, "admin")
    token = client.post("/api/login", json={"login": c["phone"], "password": c["password"]}).get_json()["token"]
    for first in (local_number(other["phone"]), other["phone"], "0", "1"):
        reply = simulate(client, token, first, "0000").get_json()
        assert reply["end"] and "only logs in with your own number" in reply["screen"]
    with app_module.app.app_context():
        assert fetch_one("SELECT failed_attempts FROM users WHERE phone = ?", (other["phone"],))["failed_attempts"] == 0
