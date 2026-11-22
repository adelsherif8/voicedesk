"""Private demos: the live "Talk to this agent" call is only for people who asked.

Every public link to a demo page (site, blog, Upwork, old emails) now shows a short request form instead of the
call button. A request is emailed to Adel (through adelatya.com's contact form, server to server). He replies with
a private link: /agent/<page>?invite=<label>.<signature>. Opening it once sets a cookie, so the call works on that
browser for 14 days.

  DEMO_GATE=off      turns the gate off (old behaviour: anyone can call)
  python -m app.demo_gate "Plumb Works"    prints an invite link for each demo page
Signatures are HMAC-SHA256 keyed by RETELL_API_KEY (already set wherever calls can happen), so no new secret.
"""
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.request

COOKIE = "vd_invite"
COOKIE_DAYS = 14
CONTACT_URL = os.getenv("DEMO_REQUEST_FORWARD", "https://adelatya.com/api/contact")
_LABEL = re.compile(r"^[A-Za-z0-9 &'.,-]{1,40}$")


def enabled() -> bool:
    return os.getenv("DEMO_GATE", "on").strip().lower() not in ("off", "0", "false", "no")


def _key() -> bytes:
    return os.getenv("RETELL_API_KEY", "").strip().encode()


def sign(label: str) -> str:
    """Invite token for one person or business, e.g. sign("Plumb Works") -> "Plumb-Works.3f9a…"."""
    label = re.sub(r"\s+", "-", label.strip())[:40]
    sig = hmac.new(_key(), f"demo-invite:{label}".encode(), hashlib.sha256).hexdigest()[:16]
    return f"{label}.{sig}"


def valid(token: str | None) -> bool:
    if not token or "." not in token or not _key():
        return False
    label, sig = token.rsplit(".", 1)
    good = hmac.new(_key(), f"demo-invite:{label}".encode(), hashlib.sha256).hexdigest()[:16]
    return hmac.compare_digest(sig, good)


def allowed(request) -> bool:
    """True when the live call may start for this visitor: gate off, or a valid invite in the URL or cookie."""
    if not enabled():
        return True
    return valid(request.query_params.get("invite")) or valid(request.cookies.get(COOKIE))


def clean(v, n):
    return str(v or "").replace("\r", " ").replace("\n", " ").strip()[:n]


_recent: dict[str, list[float]] = {}


def rate_ok(ip: str, per_hour: int = 5) -> bool:
    now = time.time()
    hits = [t for t in _recent.get(ip, []) if now - t < 3600]
    if len(hits) >= per_hour:
        _recent[ip] = hits
        return False
    _recent[ip] = hits + [now]
    return True


def forward(slug: str, agent_name: str, data: dict) -> tuple[bool, str]:
    """Send the request to Adel through the site's contact form. Returns (ok, error)."""
    name, email = clean(data.get("name"), 120), clean(data.get("email"), 200)
    business, phone = clean(data.get("business"), 120), clean(data.get("phone"), 40)
    if not name:
        return False, "Please add your name."
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]{2,}", email):
        return False, "That email address doesn't look right."
    label = business if _LABEL.fullmatch(business or "") else name if _LABEL.fullmatch(name) else "Guest"
    link = f"https://voicedesk-h31g.onrender.com/agent/{slug}?invite={sign(label)}"
    if business and slug in ("recovery", "dental", "realty", "receptionist", "restaurant", "support", "voicemail"):
        link += "&biz=" + urllib.request.quote(business)
    message = (f"Demo request: {agent_name} ({slug})\nBusiness: {business or '-'}\nPhone: {phone or '-'}\n\n"
               f"Private link to send them (works 14 days on their browser):\n{link}\n\n"
               f"Before sending: make sure the Retell account has credit.")
    body = json.dumps({"name": name, "email": email, "company": business, "need": "AI voice agent",
                       "message": message, "page": f"voicedesk /agent/{slug}"}).encode()
    try:
        req = urllib.request.Request(CONTACT_URL, data=body, headers={"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            ok = json.loads(r.read() or b"{}").get("ok", False)
        return (True, "") if ok else (False, "Couldn't send the request. Please email adel@adelatya.com.")
    except Exception:
        return False, "Couldn't send the request right now. Please email adel@adelatya.com."


if __name__ == "__main__":
    who = " ".join(sys.argv[1:]) or "Guest"
    tok = sign(who)
    for slug in ("recovery", "dental", "realty", "receptionist", "restaurant", "support", "voicemail"):
        print(f"https://voicedesk-h31g.onrender.com/agent/{slug}?invite={tok}")
