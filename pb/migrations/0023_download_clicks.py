"""Clicks on the app download links (/android), for the download funnel in Oduma Corp's admin.

One row per click: which app, where the click came from (?ref= or the referring site's host, else "direct") and the kind
of device (android, iphone, desktop, other). No IP address, phone number or full user agent is stored.
"""


def up(db, m):
    db.execute(f"""CREATE TABLE IF NOT EXISTS download_clicks (
                     id {m.id_col}, platform TEXT NOT NULL, source TEXT NOT NULL, device TEXT NOT NULL,
                     created_at INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_download_clicks_time ON download_clicks(created_at)")
