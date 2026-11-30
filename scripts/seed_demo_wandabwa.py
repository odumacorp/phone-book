"""seed_demo_wandabwa: create the "Wandabwa Advocates (Demo)" organisation from scripts/demo/wandabwa.json.

    python scripts/seed_demo_wandabwa.py --dry-run                       # local database: what it would do
    python scripts/seed_demo_wandabwa.py                                 # local database
    python scripts/seed_demo_wandabwa.py --use-env-database --dry-run    # the DATABASE_URL in the environment / .env

Set DEMO_ADMIN_PHONE, DEMO_ASSOCIATE_PHONE, DEMO_CONVEYANCING_CLIENT_PHONE, DEMO_LITIGATION_CLIENT_PHONE and
DEMO_AGENT_PHONE (environment or .env). Passwords and PINs are generated and printed once: they aren't saved anywhere.

Optional DEMO_DEFAULT_PASSWORD: every member of the demo then gets an account with this one password (PINs stay random).
Anyone who learns or guesses it can log in as any of them, the firm administrator included, so think before using it on a
public server.

Before seeding a server, it must be running this code with DEMO_SMS_ALLOWLIST set. See pb/demo/ for the rules.
"""
import argparse
import os
import sys

import demo_cli


def main(argv=None):
    parser = argparse.ArgumentParser(description="Create the Wandabwa Advocates demo organisation.")
    parser.add_argument("--dry-run", action="store_true", help="do everything, then roll it all back")
    parser.add_argument("--use-env-database", action="store_true", help="use DATABASE_URL (e.g. production)")
    parser.add_argument("--data", help="another data file")
    args = parser.parse_args(argv)
    target = demo_cli.prepare(args.use_env_database)

    from pb.demo import guard, seed as demo
    from pb.text import local_number
    from pb.web import app

    print(f"Database: {target}")
    try:
        with app.app_context():
            data = demo.load(args.data or demo.DATA_FILE)
            logins = demo.logins_from_env()
            allowed = guard.allowlist()
            if args.use_env_database and not args.dry_run:
                print("Is the server running this code, with DEMO_SMS_ALLOWLIST set there? Without it, demo numbers can be texted.")
                if input("Type SEED to create the demo in this database: ").strip() != "SEED":
                    sys.exit("Stopped. Nothing was changed.")
            shared = os.getenv("DEMO_DEFAULT_PASSWORD", "")
            if shared:
                print("DEMO_DEFAULT_PASSWORD is set: every demo account gets that same password.")
            result = demo.seed(data, logins, dry_run=args.dry_run, default_password=shared)
    except demo.SeedError as e:
        sys.exit(f"Stopped, nothing was changed.\n{e}")

    if args.dry_run:
        print("\nDRY RUN: everything below was rolled back.")
        for line in result["log"] or ["nothing to create: the demo is already complete"]:
            print(" ", line)
    created = ", ".join(f"{n} {kind}" for kind, n in result["created"].items()) or "nothing (already complete)"
    print(f"\n{'Would create' if args.dry_run else 'Created'}: {created}")
    print("The organisation " + ("would have: " if args.dry_run else "has: ")
          + ", ".join(f"{n} {k}" for k, n in result["totals"].items()))
    if not args.dry_run:
        print(f"Organisation id: {result['tenant_id']}")
    if not args.dry_run:
        site = os.getenv("DEMO_PUBLIC_URL") or ("https://phone-book.odumacorp.com" if args.use_env_database else "http://127.0.0.1:8799")
        print(f"Link to give the organisation (no passwords on it): {site.rstrip('/')}{result['link']}")
    d = result["dates"]
    if result["created"].get("notice"):
        print(f"Dates: offices close {d['closing']}, hearing {d['hearing']}, signing {d['signing']}, new Mombasa hours {d['hours']}")
    for warning in result["warnings"]:
        print(f"WARNING: {warning}")
    missing = [local_number(p) for p in logins.values() if p not in allowed]
    if missing:
        print("Note: not on DEMO_SMS_ALLOWLIST here (SMS to them is blocked): " + ", ".join(missing))
    print("\nDemo logins" + (" (dry run: no credentials are made)" if args.dry_run else
                              " — passwords and PINs are shown only now; write them down"))
    for e in result["logins"]:
        print(f"  {e['what']}\n    {e['name']}  {local_number(e['phone'])}")
        if args.dry_run:
            print(f"    {'would get a new account' if e['status'] == 'new account' else e['status']}")
        elif e["password"]:
            print(f"    password: {e['password']}    USSD PIN: {e['pin']}")
        else:
            print(f"    {e['status']}")


if __name__ == "__main__":
    main()
