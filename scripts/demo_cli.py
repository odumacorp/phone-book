"""Shared by seed_demo_wandabwa.py and remove_demo_wandabwa.py: choose the database safely, then load the app's code.

By default the LOCAL SQLite database is used (phonebook.db, or DB_PATH). The DATABASE_URL in the environment or .env
(production) is used only with --use-env-database. The app itself is never started, so nothing is migrated.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def prepare(use_env_database):
    """Set the environment before any pb module is imported. Returns a description of the database."""
    os.environ["POSTHOG_KEY"] = ""  # analytics are sent as things happen, even if the transaction rolls back
    os.environ["AT_API_KEY"] = ""  # these commands never text or call anyone
    if not use_env_database:
        os.environ["DATABASE_URL"] = ""
        os.environ["DATABASE_URL_UNPOOLED"] = ""
    sys.path.insert(0, ROOT)
    from pb.config import DATABASE_URL, DB_PATH
    if not use_env_database:
        if not os.path.exists(DB_PATH):
            sys.exit(f"No local database at {DB_PATH}. Start the app once first: DATABASE_URL= python app.py")
        return f"local SQLite file {DB_PATH}"
    if not DATABASE_URL:
        sys.exit("--use-env-database was given, but DATABASE_URL isn't set.")
    return "Postgres at " + DATABASE_URL.split("@")[-1].split("?")[0]  # host and database, never the password
