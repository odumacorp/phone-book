"""The usage feed for Oduma Corp's admin (/api/stats/app) and the download-click count on /android."""
import time

from conftest import app_module
from pb.db import execute, fetch_all

TOKEN = "stats-token-for-tests"
ANDROID_UA = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"


def test_feed_is_off_without_a_token_and_needs_the_right_one(client, monkeypatch):
    monkeypatch.delenv("STATS_API_TOKEN", raising=False)
    assert client.get("/api/stats/app").status_code == 404
    monkeypatch.setenv("STATS_API_TOKEN", TOKEN)
    assert client.get("/api/stats/app").status_code == 401
    assert client.get("/api/stats/app", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = client.get("/api/stats/app?days=30", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    assert len(r.get_json()["daily"]) == 30


def test_download_clicks_are_counted_without_personal_data(client):
    r = client.get("/android?ref=odumacorp-demo", headers={"User-Agent": ANDROID_UA})
    assert r.status_code == 302 and r.headers["Location"].endswith("remote-phonebook.apk")
    client.get("/android", headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)",
                                    "Referer": "https://www.odumacorp.com/products/remote-phonebook/"})
    client.get("/android", headers={"User-Agent": "WhatsApp/2.23 A"})  # link previews are not people
    client.get("/android?ref=<script>", headers={"User-Agent": ANDROID_UA})
    with app_module.app.test_request_context():
        rows = [(r["source"], r["device"]) for r in fetch_all("SELECT source, device FROM download_clicks ORDER BY id")]
        cols = [r["name"] for r in fetch_all("PRAGMA table_info(download_clicks)")] if not app_module.app.config.get("PG") else []
    assert rows == [("odumacorp-demo", "android"), ("odumacorp.com", "desktop"), ("direct", "android")]
    assert not {"ip", "user_agent", "phone"} & set(cols)


def test_feed_figures(client, register, monkeypatch):
    monkeypatch.setenv("STATS_API_TOKEN", TOKEN)
    register(phone="0711000001")
    register(phone="0711000002")
    now = int(time.time())
    with app_module.app.test_request_context():
        real, test = (r["phone"] for r in fetch_all("SELECT phone FROM users ORDER BY phone"))
        execute("UPDATE users SET created_at = ? WHERE phone = ?", (now - 10 * 86400, real))
        execute("UPDATE users SET is_test = 1 WHERE phone = ?", (test,))
        for owner, channel, ago in ((real, "ussd", 3600), (real, "android", 2 * 86400), (test, "web", 60)):
            execute("INSERT INTO lookups (owner, channel, kind, created_at) VALUES (?, ?, 'contacts', ?)", (owner, channel, now - ago))
        execute("INSERT INTO ussd_failures (caller, kind, created_at) VALUES ('x', 'timeout', ?)", (now - 60,))
    data = client.get("/api/stats/app", headers={"Authorization": f"Bearer {TOKEN}"}).get_json()
    assert data["totals"]["users"] == 1  # the test account is left out
    assert data["active"]["dau"] == 1 and data["active"]["mau"] == 1
    assert data["active"]["mau_by_channel"] == {"ussd": 1, "android": 1, "ios": 0, "web": 0}
    assert data["retention"]["d1"] == {"eligible": 1, "retained": 1}
    assert data["retention"]["d30"]["eligible"] == 0
    assert data["ussd"]["active"]["mau"] == 1 and data["mobile"]["active"]["android_mau"] == 1
    assert data["web"]["active"]["mau"] == 0  # only the test account used the web
    assert sum(d["failures"] for d in data["ussd"]["daily"]) == 1
    assert data["ussd"]["failures_by_kind"] == [{"kind": "timeout", "n": 1}]
    # retention is per channel: the one Android use is the first, and there's no later one yet
    assert data["mobile"]["retention"]["d1"]["eligible"] == 1 and data["mobile"]["retention"]["d1"]["retained"] == 0
    assert real not in str(data) and real[-9:] not in str(data)  # no phone numbers leave the service


def test_signup_channel_and_app_login_platform_and_version(client, fake_sms):
    client.post("/api/register/request", json={"phone": "0711000009"}, headers={"X-Platform": "ios"})
    full = "+254711000009"
    code = next(m for to, m in reversed(fake_sms.wait()) if to == full).split(" code is ")[1][:6]
    r = client.post("/api/register/confirm", headers={"X-Platform": "ios", "X-App-Version": "1.2.0"},
                    json={"phone": "0711000009", "code": code, "name": "Wanjiru", "password": "secret-pass-1", "pin": "1234"})
    assert r.status_code == 200
    with app_module.app.test_request_context():
        u = fetch_all("SELECT signup_channel FROM users WHERE phone LIKE '%711000009'")[0]
        s = fetch_all("SELECT platform, app_version FROM app_sessions WHERE owner LIKE '%711000009'")[0]
    assert u["signup_channel"] == "ios" and (s["platform"], s["app_version"]) == ("ios", "1.2.0")
    # a newer app version shows up as the session is used
    token = r.get_json()["token"]
    with app_module.app.test_request_context():
        execute("UPDATE app_sessions SET last_seen = last_seen - 120 WHERE owner LIKE '%711000009'")
    client.get("/api/contacts", headers={"Authorization": f"Bearer {token}", "X-App-Version": "1.3.0<script>"})
    client.get("/api/contacts", headers={"Authorization": f"Bearer {token}", "X-App-Version": "1.3.0"})
    with app_module.app.test_request_context():
        execute("UPDATE app_sessions SET last_seen = last_seen - 120 WHERE owner LIKE '%711000009'")
    client.get("/api/contacts", headers={"Authorization": f"Bearer {token}", "X-App-Version": "1.3.0"})
    with app_module.app.test_request_context():
        assert fetch_all("SELECT app_version FROM app_sessions WHERE owner LIKE '%711000009'")[0]["app_version"] == "1.3.0"


def test_website_visits_are_counted_privately(client, monkeypatch):
    monkeypatch.setenv("STATS_API_TOKEN", TOKEN)
    ua = {"User-Agent": ANDROID_UA}
    client.get("/", headers={**ua, "Referer": "https://www.google.com/"})
    client.get("/", headers=ua)                               # same browser, same day: one visitor
    client.get("/demo?ref=sms-campaign", headers=ua)
    client.get("/", headers={"User-Agent": "Googlebot/2.1"})  # bots are not visitors
    with app_module.app.test_request_context():
        rows = fetch_all("SELECT path, source, device, visitor FROM page_views ORDER BY id")
    assert [(r["path"], r["source"], r["device"]) for r in rows] == [
        ("/", "google.com", "android"), ("/", "direct", "android"), ("/demo", "sms-campaign", "android")]
    assert len({r["visitor"] for r in rows}) == 1 and all(len(r["visitor"]) == 16 for r in rows)
    data = client.get("/api/stats/app", headers={"Authorization": f"Bearer {TOKEN}"}).get_json()
    today = data["web"]["daily"][-1]
    assert (today["views"], today["visitors"], today["demo"]) == (3, 1, 1)
    assert {"source": "google.com", "n": 1} in data["web"]["sources"]
    assert rows[0]["visitor"] not in str(data)  # visitor hashes stay here


def test_breakdowns_cover_only_the_focus_period_and_retention_uses_90_days(client, ctx):
    from pb import app_stats
    now = int(time.time())
    execute("INSERT INTO page_views (path, source, device, visitor, created_at) VALUES ('/', 'old.example', 'desktop', 'a', ?)", (now - 40 * 86400,))
    execute("INSERT INTO page_views (path, source, device, visitor, created_at) VALUES ('/', 'new.example', 'android', 'b', ?)", (now - 3600,))
    data = app_stats.build(60, now=now, focus=30)
    assert len(data["web"]["daily"]) == 60 and data["focus"] == 30
    assert sum(d["views"] for d in data["web"]["daily"]) == 2           # the series covers both periods
    assert [r["source"] for r in data["web"]["sources"]] == ["new.example"]  # the breakdown only the last 30 days
    assert data["retention_days"] == 90


def test_lists_mask_phone_numbers_and_link_by_reference(client, register, monkeypatch, staff_client):
    monkeypatch.setenv("STATS_API_TOKEN", TOKEN)
    register(phone="0711000021", name="Achieng")
    now = int(time.time())
    with app_module.app.test_request_context():
        phone = fetch_all("SELECT phone FROM users WHERE name = 'Achieng'")[0]["phone"]
        execute("INSERT INTO ussd_sessions (owner, caller, network, started_at, last_active, reached_contact) "
                "VALUES (?, '+254722000000', '63902', ?, ?, 1)", (phone, now - 100, now - 40))
        execute("INSERT INTO login_logs (owner, caller, network, success, reason, created_at) VALUES (?, ?, '63902', 0, 'wrong_pin', ?)",
                (phone, phone, now))
    h = {"Authorization": f"Bearer {TOKEN}"}
    users = client.get("/api/stats/app/list?kind=users&q=achieng", headers=h).get_json()
    assert users["total"] == 1 and users["rows"][0]["name"] == "Achieng"
    row = users["rows"][0]
    assert row["phone"] == "0711 ••• 021" and "ussd" in row["channels"] and row["ussd_sessions"] == 1
    sessions = client.get("/api/stats/app/list?kind=sessions&q=0711000021", headers=h).get_json()
    s = sessions["rows"][0]
    assert (s["network"], s["seconds"], s["reached_contact"], s["other_phone"]) == ("Safaricom", 60, True, True)
    logins = client.get("/api/stats/app/list?kind=logins", headers=h).get_json()
    assert logins["rows"][0]["reason"] == "wrong_pin" and not logins["rows"][0]["success"]
    for data in (users, sessions, logins):
        assert phone not in str(data["rows"]) and phone[4:] not in str(data["rows"])  # numbers never leave in full
    assert client.get("/api/stats/app/list?kind=users").status_code == 401
    # the reference opens the person's page for signed-in staff only
    assert client.get(f"/platform/people/ref/{row['ref']}").status_code in (302, 303)  # to the staff login
    sc, _ = staff_client()
    r = sc.get(f"/platform/people/ref/{row['ref']}")
    assert r.status_code == 302 and r.headers["Location"].endswith("/platform/people/" + phone.lstrip("+"))
    assert sc.get("/platform/people/ref/0000000000000000").status_code == 404
