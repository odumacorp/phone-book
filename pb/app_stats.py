"""Usage statistics for Oduma Corp's admin (odumacorp.com → Admin → App downloads), split by channel.

GET /api/stats/app?days=90 with "Authorization: Bearer <STATS_API_TOKEN>". The token is set in the environment on both
services; without it the endpoint doesn't exist (404). Only totals leave this service: no phone numbers, names, contacts
or visitor hashes. Test accounts are left out of every figure.

Channels: "ussd" (dialling *384*88041#), "mobile" (the Android and iPhone apps) and "web" (the website and web app).

Definitions (also shown in the admin):
- active: the person opened their contacts on that channel (lookups), or used the USSD menu; dau/wau/mau = distinct
  people active in the last 1/7/30 days.
- retention dN: of the people whose first use of the channel was at least N days ago (inside the window), the share who
  used that channel again N or more days after that first use (cohorts: the last 90 days, whatever period is shown).
  Overall retention starts from sign-up.
- download clicks: taps on /android (the APK file itself is counted by GitHub).
- page views: /, /demo and /app; unique visitors are counted per day with a hash that changes daily.
"""
import datetime
import hashlib
import hmac
import os
import re
import time
from urllib.parse import urlparse

from flask import abort, jsonify, request

from pb.config import SECRET_KEY
from pb.db import execute, fetch_all
from pb.web import app

EAT = datetime.timezone(datetime.timedelta(hours=3))
BOT_RE = re.compile(r"bot|crawl|spider|slurp|preview|facebookexternalhit|whatsapp|curl|wget|python-requests|headless|"
                    r"lighthouse|monitor|uptime", re.I)
# lookups.channel → the admin's channel tabs
CHANNEL_OF = {"ussd": "ussd", "android": "mobile", "ios": "mobile", "web": "web"}


# ---------------------------------------------------------------- recording (never blocks the page)

def _visit_basics():
    """(source, device) for a human request, or None for bots and link previews."""
    ua = request.headers.get("User-Agent", "")
    if not ua or BOT_RE.search(ua):
        return None
    ref = (request.args.get("ref") or "").strip().lower()
    source = ref if re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}", ref or "-") else ""
    if not source:
        host = (urlparse(request.referrer or "").hostname or "").lower()
        source = host[4:] if host.startswith("www.") else (host or "direct")
    low = ua.lower()
    device = ("android" if "android" in low else "iphone" if ("iphone" in low or "ipad" in low)
              else "desktop" if any(w in low for w in ("windows", "macintosh", "x11", "cros")) else "other")
    return source[:60], device


def record_download_click(platform):
    """Count a tap on a download link."""
    try:
        basics = _visit_basics()
        if basics:
            execute("INSERT INTO download_clicks (platform, source, device, created_at) VALUES (?, ?, ?, ?)",
                    (platform, basics[0], basics[1], int(time.time())))
    except Exception:
        pass


def record_page_view(path):
    """Count a view of the website or an open of the web app. The visitor hash includes today's date, so it counts
    unique visitors per day and can't link visits across days; the IP address itself is never stored."""
    try:
        basics = _visit_basics()
        if not basics:
            return
        # A click from our own pages (e.g. the homepage's "Get started") isn't a new source
        source = "internal" if basics[0] in ("phone-book.odumacorp.com", "127.0.0.1", "localhost") else basics[0]
        ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
        day = datetime.datetime.now(EAT).date().isoformat()
        visitor = hmac.new((SECRET_KEY or "pb").encode(), f"{day}|{ip}|{request.headers.get('User-Agent', '')}".encode(),
                           hashlib.sha256).hexdigest()[:16]
        execute("INSERT INTO page_views (path, source, device, visitor, created_at) VALUES (?, ?, ?, ?, ?)",
                (path, source, basics[1], visitor, int(time.time())))
    except Exception:
        pass


# ---------------------------------------------------------------- the stats feed

def _authorised():
    token = os.getenv("STATS_API_TOKEN", "")
    if not token:
        abort(404)
    header = request.headers.get("Authorization", "")
    return header.startswith("Bearer ") and hmac.compare_digest(header[7:].encode(), token.encode())


def _day(ts):
    return datetime.datetime.fromtimestamp(ts, EAT).date()


def _tally(values, key, limit=None):
    out = {}
    for v in values:
        v = v if v not in (None, "") else "unknown"
        out[v] = out.get(v, 0) + 1
    rows = [{key: k, "n": n} for k, n in sorted(out.items(), key=lambda kv: (-kv[1], str(kv[0])))]
    return rows[:limit] if limit else rows


RETENTION_DAYS = 90  # retention cohorts: people who started in the last 90 days, whatever period is shown


def build(days=90, now=None, focus=None):
    """days: the daily series' length. focus: the most recent days the breakdowns (networks, pages, sources...) cover;
    the admin asks for twice its period so it can compare with the period before, but breaks down only its period."""
    now = int(now or time.time())
    today = _day(now)
    focus = min(days, focus or days)
    first = today - datetime.timedelta(days=days - 1)
    start = int(datetime.datetime.combine(first, datetime.time(0), EAT).timestamp())
    fstart = int(datetime.datetime.combine(today - datetime.timedelta(days=focus - 1), datetime.time(0), EAT).timestamp())
    rstart = now - RETENTION_DAYS * 86400
    # earlier activity still counts for wau/mau and for "first use"
    look_back = min(start, rstart) - 30 * 86400
    day_list = [first + datetime.timedelta(days=i) for i in range(days)]

    test = {r["phone"] for r in fetch_all("SELECT phone FROM users WHERE is_test = 1")}
    users = [r for r in fetch_all("SELECT phone, created_at, signup_channel FROM users") if r["phone"] not in test]

    # activity: (owner, tab channel, platform, time)
    acts = []
    for r in fetch_all("SELECT owner, channel, created_at FROM lookups WHERE created_at >= ?", (look_back,)):
        if r["owner"] not in test and r["channel"] in CHANNEL_OF:
            acts.append((r["owner"], CHANNEL_OF[r["channel"]], r["channel"], r["created_at"]))
    ussd_rows = [r for r in fetch_all(
        "SELECT owner, network, started_at, last_active, ended_at, end_reason, reached_contact FROM ussd_sessions "
        "WHERE started_at >= ?", (look_back,)) if r["owner"] not in test]
    acts += [(r["owner"], "ussd", "ussd", r["started_at"]) for r in ussd_rows]

    def active_in(n, channel=None, platform=None):
        since = now - n * 86400
        return len({o for o, c, p, t in acts if t >= since and (not channel or c == channel)
                    and (not platform or p == platform)})

    def daily_active(channel=None, platform=None):
        out = {d: set() for d in day_list}
        for o, c, p, t in acts:
            if (not channel or c == channel) and (not platform or p == platform):
                d = _day(t)
                if d in out:
                    out[d].add(o)
        return {d: len(s) for d, s in out.items()}

    def retention(channel=None):
        """First use of the channel (inside the window) → used it again N+ days later."""
        times = {}
        for o, c, _p, t in acts:
            if not channel or c == channel:
                times.setdefault(o, []).append(t)
        firsts = {o: min(ts) for o, ts in times.items()}
        if channel is None:  # overall: from sign-up
            firsts.update({u["phone"]: u["created_at"] for u in users if u["created_at"]})
        out = {}
        for n in (1, 7, 30):
            cohort = [o for o, f in firsts.items() if rstart <= f <= now - n * 86400]
            kept = sum(1 for o in cohort if any(t >= firsts[o] + n * 86400 for t in times.get(o, ())))
            out[f"d{n}"] = {"eligible": len(cohort), "retained": kept}
        return out

    def per_day(times):
        out = {d: 0 for d in day_list}
        for t in times:
            d = _day(t)
            if d in out:
                out[d] += 1
        return out

    def series(**named):
        """{name: {day: n}} → [{"day", name: n, ...}]"""
        return [{"day": d.isoformat(), **{k: v.get(d, 0) for k, v in named.items()}} for d in day_list]

    in_range = [u for u in users if u["created_at"] and u["created_at"] >= start]
    in_focus = [u for u in in_range if u["created_at"] >= fstart]

    def signups_on(*channels):
        return per_day(u["created_at"] for u in in_range if (u["signup_channel"] or "") in channels)

    # ---- USSD
    in_window = [r for r in ussd_rows if r["started_at"] >= start]
    focused = [r for r in in_window if r["started_at"] >= fstart]
    logins = [r for r in fetch_all("SELECT owner, success, reason, created_at FROM login_logs WHERE created_at >= ?",
                                   (start,)) if r["owner"] not in test]
    failures = fetch_all("SELECT kind, created_at FROM ussd_failures WHERE created_at >= ?", (start,))
    lengths = sorted(max(0, (r["ended_at"] or r["last_active"]) - r["started_at"]) for r in focused)
    hours = [0] * 24
    for r in focused:
        hours[datetime.datetime.fromtimestamp(r["started_at"], EAT).hour] += 1
    ussd = {
        "active": {"dau": active_in(1, "ussd"), "wau": active_in(7, "ussd"), "mau": active_in(30, "ussd")},
        "retention": retention("ussd"),
        "daily": series(active=daily_active("ussd"), sessions=per_day(r["started_at"] for r in in_window),
                        completed=per_day(r["started_at"] for r in in_window if r["reached_contact"]),
                        failures=per_day(r["created_at"] for r in failures),
                        logins=per_day(r["created_at"] for r in logins),
                        login_failed=per_day(r["created_at"] for r in logins if not r["success"])),
        "networks": _tally((r["network"] for r in focused), "network"),
        "login_outcomes": _tally((r["reason"] for r in logins if r["created_at"] >= fstart), "reason"),
        "failures_by_kind": _tally((r["kind"] for r in failures if r["created_at"] >= fstart), "kind"),
        "median_session_seconds": lengths[len(lengths) // 2] if lengths else None,
        "hours": hours,
    }

    # ---- Mobile app (Android + iPhone); the web app's logins are app_sessions too, with platform "web"
    sessions = [r for r in fetch_all(
        "SELECT owner, platform, app_version, created_at, last_seen, ended_at FROM app_sessions "
        "WHERE last_seen >= ? OR created_at >= ?", (look_back, start)) if r["owner"] not in test]
    live = [r for r in sessions if not r["ended_at"] and r["last_seen"] >= now - 30 * 86400]
    native = [r for r in sessions if r["platform"] != "web"]  # before platforms were recorded: the Android app
    clicks = fetch_all("SELECT source, device, created_at FROM download_clicks WHERE created_at >= ?", (start,))
    mobile = {
        "active": {"dau": active_in(1, "mobile"), "wau": active_in(7, "mobile"), "mau": active_in(30, "mobile"),
                   "android_mau": active_in(30, "mobile", "android"), "ios_mau": active_in(30, "mobile", "ios")},
        "retention": retention("mobile"),
        "daily": series(active=daily_active("mobile"), android=daily_active("mobile", "android"),
                        ios=daily_active("mobile", "ios"), signups=signups_on("android", "ios"),
                        logins=per_day(r["created_at"] for r in native if r["created_at"] >= start),
                        download_clicks=per_day(r["created_at"] for r in clicks)),
        "devices_signed_in": _tally((r["platform"] or "android" for r in live if r["platform"] != "web"), "platform"),
        "versions": _tally((r["app_version"] for r in live if r["platform"] != "web"), "version"),
        "clicks_by_source": _tally((r["source"] for r in clicks if r["created_at"] >= fstart), "source", 12),
        "clicks_by_device": _tally((r["device"] for r in clicks if r["created_at"] >= fstart), "device"),
    }

    # ---- Website and web app
    views = fetch_all("SELECT path, source, device, visitor, created_at FROM page_views WHERE created_at >= ?", (start,))
    visitors = {d: set() for d in day_list}
    for r in views:
        d = _day(r["created_at"])
        if d in visitors:
            visitors[d].add(r["visitor"])
    web_logins = [r for r in sessions if r["platform"] == "web" and r["created_at"] >= start]
    web = {
        "active": {"dau": active_in(1, "web"), "wau": active_in(7, "web"), "mau": active_in(30, "web")},
        "retention": retention("web"),
        "daily": series(active=daily_active("web"), views=per_day(r["created_at"] for r in views),
                        visitors={d: len(s) for d, s in visitors.items()},
                        demo=per_day(r["created_at"] for r in views if r["path"] == "/demo"),
                        signup_opens=per_day(r["created_at"] for r in views if r["path"] == "/app?start=register"),
                        signups=signups_on("web"), logins=per_day(r["created_at"] for r in web_logins)),
        "pages": _tally((r["path"] for r in views if r["created_at"] >= fstart), "path"),
        "sources": _tally((r["source"] for r in views if r["source"] != "internal" and r["created_at"] >= fstart), "source", 12),
        "devices": _tally((r["device"] for r in views if r["created_at"] >= fstart), "device"),
    }

    return {
        "generated_at": now, "timezone": "Africa/Nairobi", "days": days, "focus": focus, "retention_days": RETENTION_DAYS,
        "totals": {"users": len(users), "signups": len(in_focus),
                   "download_clicks": sum(1 for r in clicks if r["created_at"] >= fstart)},
        "signups_by_channel": _tally((u["signup_channel"] for u in in_focus), "channel"),
        "active": {"dau": active_in(1), "wau": active_in(7), "mau": active_in(30),
                   "mau_by_channel": {c: active_in(30, platform=c) for c in ("ussd", "android", "ios", "web")}},
        "retention": retention(None),
        "daily": series(active=daily_active(), signups=per_day(u["created_at"] for u in in_range),
                        download_clicks=per_day(r["created_at"] for r in clicks)),
        "ussd": ussd, "mobile": mobile, "web": web,
    }


@app.route("/api/stats/app", methods=["GET"])
def app_stats():
    if not _authorised():
        return jsonify({"error": "unauthorised"}), 401
    try:
        days = min(180, max(7, int(request.args.get("days", 90))))
        focus = min(days, max(1, int(request.args.get("focus", days))))
    except ValueError:
        days, focus = 90, 90
    response = jsonify(build(days, focus=focus))
    response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------- lists (registered users, USSD activity)
# GET /api/stats/app/list?kind=users|sessions|logins|failures&page=1&q=  (same token)
# Phone numbers leave masked (0712 ••• 678) with a "ref": an opaque code that /platform/people/ref/<ref> turns back into
# the person's page for signed-in staff, so the full number never appears on odumacorp.com.

LIST_PAGE = 25
LIST_KINDS = ("users", "sessions", "logins", "failures")


def mask(phone):
    from pb.text import local_number
    local = local_number(phone or "") or ""
    return f"{local[:4]} ••• {local[-3:]}" if len(local) >= 8 else ("•••" if phone else "")


def ref(phone):
    return hmac.new((SECRET_KEY or "pb").encode(), f"ref|{phone}".encode(), hashlib.sha256).hexdigest()[:16]


def phone_from_ref(code):
    for r in fetch_all("SELECT phone FROM users"):
        if hmac.compare_digest(ref(r["phone"]), str(code)):
            return r["phone"]
    return None


def _matches(q, *phones, text=""):
    if not q:
        return True
    digits = "".join(ch for ch in q if ch.isdigit())
    from pb.text import local_number
    return (q.lower() in (text or "").lower()) or bool(digits) and any(
        digits in (p or "") or digits in (local_number(p or "") or "") for p in phones)


def build_list(kind, page=1, q=""):
    from pb.ussd.session import NETWORKS
    test = {r["phone"] for r in fetch_all("SELECT phone FROM users WHERE is_test = 1")}
    q = " ".join(str(q or "").split())[:40]
    rows = []
    if kind == "users":
        last = {}

        def seen(owner, t, channel):
            if owner and t and (owner not in last or t > last[owner][0]):
                last[owner] = (t, channel)
        for r in fetch_all("SELECT owner, MAX(created_at) AS t FROM lookups GROUP BY owner"):
            seen(r["owner"], r["t"], "contacts")
        for r in fetch_all("SELECT owner, MAX(started_at) AS t FROM ussd_sessions GROUP BY owner"):
            seen(r["owner"], r["t"], "ussd")
        for r in fetch_all("SELECT owner, MAX(last_seen) AS t FROM app_sessions GROUP BY owner"):
            seen(r["owner"], r["t"], "app")
        channels = {}
        for r in fetch_all("SELECT DISTINCT owner, channel FROM lookups"):
            channels.setdefault(r["owner"], set()).add(r["channel"])
        for r in fetch_all("SELECT DISTINCT owner FROM ussd_sessions"):
            channels.setdefault(r["owner"], set()).add("ussd")
        sessions = {r["owner"]: r["n"] for r in fetch_all("SELECT owner, COUNT(*) AS n FROM ussd_sessions GROUP BY owner")}
        from pb.tenancy import tenants as tenancy
        in_orgs = tenancy.phones_in_organisations()
        for u in fetch_all("SELECT phone, name, created_at, signup_channel, disabled FROM users "
                           "ORDER BY COALESCE(created_at, 0) DESC, phone"):
            if u["phone"] in test or not _matches(q, u["phone"], text=u["name"]):
                continue
            rows.append({"name": u["name"] or "", "phone": mask(u["phone"]), "ref": ref(u["phone"]),
                         "created_at": u["created_at"], "signup_channel": u["signup_channel"] or "",
                         "last_active": (last.get(u["phone"]) or (None,))[0],
                         "channels": sorted(channels.get(u["phone"], ())), "ussd_sessions": sessions.get(u["phone"], 0),
                         "in_organisation": u["phone"] in in_orgs, "disabled": bool(u["disabled"])})
    elif kind == "sessions":
        for r in fetch_all("SELECT owner, caller, network, started_at, last_active, ended_at, end_reason, reached_contact "
                           "FROM ussd_sessions ORDER BY started_at DESC LIMIT 5000"):
            if r["owner"] in test or not _matches(q, r["owner"], r["caller"]):
                continue
            rows.append({"started_at": r["started_at"], "phone": mask(r["owner"]), "ref": ref(r["owner"]),
                         "other_phone": bool(r["caller"] and r["caller"] != r["owner"]),
                         "network": NETWORKS.get(r["network"] or "", r["network"] or ""),
                         "seconds": max(0, (r["ended_at"] or r["last_active"]) - r["started_at"]),
                         "reached_contact": bool(r["reached_contact"]), "end_reason": r["end_reason"] or ("open" if not r["ended_at"] else "")})
    elif kind == "logins":
        for r in fetch_all("SELECT owner, caller, network, success, reason, created_at FROM login_logs "
                           "ORDER BY created_at DESC LIMIT 5000"):
            if r["owner"] in test or not _matches(q, r["owner"], r["caller"]):
                continue
            rows.append({"created_at": r["created_at"], "phone": mask(r["owner"]), "ref": ref(r["owner"]),
                         "other_phone": bool(r["caller"] and r["caller"] != r["owner"]),
                         "network": NETWORKS.get(r["network"] or "", r["network"] or ""), "success": bool(r["success"]),
                         "reason": r["reason"] or ""})
    elif kind == "failures":
        for r in fetch_all("SELECT caller, kind, created_at FROM ussd_failures ORDER BY created_at DESC LIMIT 5000"):
            if r["caller"] in test or not _matches(q, r["caller"]):
                continue
            rows.append({"created_at": r["created_at"], "phone": mask(r["caller"]), "kind": r["kind"]})
    page = max(1, int(page or 1))
    return {"kind": kind, "q": q, "page": page, "per_page": LIST_PAGE, "total": len(rows),
            "rows": rows[(page - 1) * LIST_PAGE: page * LIST_PAGE]}


@app.route("/api/stats/app/list", methods=["GET"])
def app_stats_list():
    if not _authorised():
        return jsonify({"error": "unauthorised"}), 401
    kind = request.args.get("kind") if request.args.get("kind") in LIST_KINDS else "users"
    page = request.args.get("page", "1")
    response = jsonify(build_list(kind, int(page) if page.isdigit() else 1, request.args.get("q", "")))
    response.headers["Cache-Control"] = "no-store"
    return response
