"""Remove the Wandabwa Advocates demo organisation (the reverse of seed_demo_wandabwa.py). Asks before deleting.

    python scripts/remove_demo_wandabwa.py --dry-run
    python scripts/remove_demo_wandabwa.py [--use-env-database] [--include-added]

Deletes the records the seed created and the accounts it created. Accounts that existed before and the audit log are
kept. If records were added since (e.g. during a demo), it lists them and stops unless --include-added is given.
"""
import argparse
import sys

import demo_cli


def main(argv=None):
    parser = argparse.ArgumentParser(description="Remove the Wandabwa Advocates demo organisation.")
    parser.add_argument("--dry-run", action="store_true", help="show what would be removed")
    parser.add_argument("--use-env-database", action="store_true", help="use DATABASE_URL (e.g. production)")
    parser.add_argument("--include-added", action="store_true", help="also remove records added to the demo since it was seeded")
    parser.add_argument("--data", help="another data file")
    args = parser.parse_args(argv)
    target = demo_cli.prepare(args.use_env_database)

    from pb.demo import remove as demo_remove, seed as demo
    from pb.text import local_number
    from pb.web import app

    print(f"Database: {target}")
    try:
        with app.app_context():
            data = demo.load(args.data or demo.DATA_FILE)
            found = demo_remove.plan(data)
        if found is None:
            print("There's no demo organisation here. Nothing to remove.")
            return
        print(f"\n{found['name']} (organisation id {found['tenant_id']})")
        print("  Records: " + ", ".join(f"{n} {table}" for table, n in found["counts"].items()))
        print("  Accounts to delete, with everything stored in them: "
              + (", ".join(map(local_number, found["accounts_deleted"])) or "none"))
        print("  Accounts kept: " + (", ".join(map(local_number, found["accounts_kept"])) or "none"))
        if found["added"]:
            print("  Added since seeding (not demo-flagged):")
            for line in found["added"]:
                print(f"    {line}")
            if not args.include_added:
                sys.exit("Stopped, nothing was removed. To remove these too, add --include-added.")
        if args.dry_run:
            print("\nDRY RUN: nothing was removed.")
            return
        if input(f"\nType the organisation's name to remove it: ").strip() != found["name"]:
            sys.exit("The name didn't match. Nothing was removed.")
        with app.app_context():
            demo_remove.remove(data, include_added=args.include_added)
    except demo.SeedError as e:
        sys.exit(f"Stopped, nothing was removed.\n{e}")
    print("Removed. The audit log is kept.")


if __name__ == "__main__":
    main()
