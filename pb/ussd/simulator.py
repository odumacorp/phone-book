"""/simulator: try the USSD menu in the browser, against this server's real data.

It runs the same handler as /ussd, as if the logged-in person dialled from their own phone, and only that person's
number can be entered: it can't be used to guess anyone else's PIN. The PIN is still asked for and its lockout applies.
What the menu does is real too (saving a contact, texting, calling), as when dialling.
"""
import re

from flask import g, jsonify, render_template

from pb.api.auth import api_error, body_json, require_auth
from pb.text import local_number, login_phone
from pb.ussd.session import handle
from pb.web import app

SANDBOX_NETWORK = "99999"
SESSION_RE = re.compile(r"^[a-z0-9]{8,40}$")
MAX_INPUTS = 60


@app.route("/simulator", methods=["GET"])
def ussd_simulator():
    from pb.billing import ussd_codes
    return render_template("ussd_simulator.html", code=ussd_codes.main_code())


@app.route("/api/ussd/simulate", methods=["POST"])
@require_auth
def api_ussd_simulate():
    """{"session": "<random>", "inputs": ["07...", "<PIN>", "3"]} -> {"screen", "end"}: the screen after those inputs."""
    body = body_json()
    session, inputs = str(body.get("session", "")), body.get("inputs")
    if not SESSION_RE.match(session) or not isinstance(inputs, list) or len(inputs) > MAX_INPUTS:
        return api_error("Dial again.", 400)
    inputs = [str(value)[:160] for value in inputs]
    if not inputs:
        # not passed to the handler: the first screen of a new dial, without offering to resume a phone's earlier login
        text = "CON Welcome to Remote Phone-Book\nEnter your phone number:"
    elif login_phone(inputs[0]) != g.phone:
        text = f"END This simulator only logs in with your own number, {local_number(g.phone)}. Dial again."
    else:
        g.channel = "ussd"
        text = handle(g.phone, "*".join(inputs), f"web-{g.phone[1:]}-{session}", SANDBOX_NETWORK)
    return jsonify({"screen": text[4:], "end": text.startswith("END ")})
