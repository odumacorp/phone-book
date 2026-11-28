"""Per-channel figures for Oduma Corp's admin (USSD, mobile app, website):

- users.signup_channel: where the account was created (android, ios, web; empty for accounts made before this).
- app_sessions.platform / app_version: the app login's platform (android, ios, web) and the app's version
  (X-App-Version; refreshed as the session is used, so updates show).
- page_views: views of the public website (/, /demo) and opens of the web app (/app). source is ?ref= or the referring
  site; visitor is a hash of the browser that changes every day (counts unique visitors per day, can't follow anyone
  across days). No IP address or full user agent is stored.
"""


def up(db, m):
    m.add_column("users", "signup_channel", "TEXT")
    m.add_column("app_sessions", "platform", "TEXT")
    m.add_column("app_sessions", "app_version", "TEXT")
    db.execute(f"""CREATE TABLE IF NOT EXISTS page_views (
                     id {m.id_col}, path TEXT NOT NULL, source TEXT NOT NULL, device TEXT NOT NULL, visitor TEXT NOT NULL,
                     created_at INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_page_views_time ON page_views(created_at)")
