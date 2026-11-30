"""/welcome/<token>: the link to give the organisation a demo was made for. It shows where to go (platform, web app,
USSD simulator, Android app) and no passwords or phone numbers: those are given separately.

The token is random, made by the seed and kept in the demo organisation's settings, so the page only exists while the
demo does. It isn't listed anywhere or indexed by search engines.
"""
import hmac

from flask import abort, render_template

from pb.org import profile
from pb.tenancy import tenants as tenancy
from pb.tenancy.repo import TenantRepo
from pb.web import app

SETTING = "demo_link"


def token_of(tenant_id):
    row = TenantRepo(tenant_id).one("tenant_settings", "key = ?", (SETTING,))
    return row["value"] if row else None


def find(token):
    """The demo organisation this link is for, or None."""
    for tenant_id in tenancy.demo_tenants():
        expected = token_of(tenant_id)
        if expected and hmac.compare_digest(expected.encode(), str(token).encode()):
            return tenant_id
    return None


@app.route("/welcome/<token>", methods=["GET"])
def demo_welcome(token):
    from pb.billing import ussd_codes
    tenant_id = find(token)
    if tenant_id is None:
        abort(404)
    response = app.make_response(render_template(
        "demo_welcome.html", org=tenancy.tenant(tenant_id), logo=profile.logo_url(tenant_id), code=ussd_codes.main_code()))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"  # the address is the key: don't pass it on
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response
