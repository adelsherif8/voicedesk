"""VoiceDesk — shared dashboard/CRM for AI voice-agent demos.

Any voice agent (Vapi, Retell, or a manual/n8n flow) posts captured data here; the
dashboard shows every lead, call, and booking live, filterable by agent.
"""

import hashlib
import logging
import hmac
import os
import re
import threading
import time

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles

from app import db, demo_gate, scheduling, web_call

log = logging.getLogger("voicedesk")
from app.agents import AGENTS, AGENTS_BY_ID, agent_name

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
templates = Jinja2Templates(directory=os.path.join(_HERE, "templates"))
# link-preview (Open Graph) metadata per page, so shared links show a cover image and description
import json as _json
templates.env.globals["OG"] = _json.loads(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "og.json")).read())
templates.env.globals["og_key"] = None

templates.env.globals["pct"] = lambda x: "n/a" if x is None else f"{x * 100:.0f}%"
templates.env.tests["search"] = lambda value, needle: needle in str(value)

db.init()
app = FastAPI(title="VoiceDesk")
app.mount("/static", StaticFiles(directory=os.path.join(_HERE, "static")), name="static")


def _valid_agent(aid: str) -> str:
    return aid if aid in AGENTS_BY_ID else "receptionist"


def _admin_token() -> str:
    return os.getenv("ADMIN_TOKEN", "").strip()


def _is_admin(request: Request) -> bool:
    """True only for `Authorization: Bearer $ADMIN_TOKEN`, compared in constant time."""
    token = _admin_token()
    scheme, _, sent = request.headers.get("authorization", "").partition(" ")
    if not token or scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(sent.strip().encode(), token.encode())


def _admin_denied(request: Request) -> JSONResponse | None:
    """The refusal for a demo write, or None if it may proceed. Without ADMIN_TOKEN nobody may."""
    if not _admin_token():
        return JSONResponse({"ok": False, "error": "admin endpoints are disabled"}, status_code=403)
    if not _is_admin(request):
        return JSONResponse({"ok": False, "error": "bad token"}, status_code=401)
    return None


# Contact details kept out of a real caller's public record. Seed data stays whole.
_PRIVATE_META = {"address", "email", "phone", "phone_number", "dob", "date_of_birth", "card", "card_number", "ssn"}


def _public(rec: dict) -> dict:
    """A webhook record as anonymous visitors see it: what the call was about, minus contact details and the transcript."""
    meta = rec.get("meta") or {}
    if not meta.get("_live"):
        return rec
    first = (rec.get("name") or "").split()
    return {**rec, "name": first[0] if first else "", "phone": "", "email": "", "transcript": "",
            "meta": {k: v for k, v in meta.items() if k not in _PRIVATE_META}}


def _visible(request: Request, agent: str | None) -> list[dict]:
    rows = db.list_records(agent)
    return rows if _is_admin(request) else [_public(r) for r in rows]


_STD = {"name", "customer_name", "phone", "phone_number", "email", "intent", "reason",
        "outcome", "appointment", "time", "slot", "summary", "notes", "transcript", "agent", "execution_message"}


def _store(agent: str, args: dict, live: bool = False, call_id: str = "", created: float | None = None) -> int:
    meta = {k: v for k, v in args.items() if k not in _STD and v not in (None, "")}
    if live:
        meta["_live"] = True
    if call_id:
        meta["_call"] = call_id
    return db.add({
        "agent": agent,
        "name": args.get("name") or args.get("customer_name") or "",
        "phone": args.get("phone") or args.get("phone_number") or "",
        "email": args.get("email") or "",
        "intent": args.get("intent") or args.get("reason") or "",
        "outcome": args.get("outcome") or "captured",
        "appointment": args.get("appointment") or args.get("time") or args.get("slot") or "",
        "summary": args.get("summary") or args.get("notes") or "",
        "transcript": args.get("transcript") or "",
        "meta": meta,
        "created": created or time.time(),
    })


# Render's free plan keeps no disk, so every restart or deploy starts from the seed data. Retell keeps each
# call's function-call arguments, so on boot the saved actions of recent real calls are written back.
_SAVE_TOOLS = {"save_lead", "log_outcome", "book_patient", "save_order", "log_ticket", "take_message",
               "book_appointment", "transfer_to_human"}


NOT_SAVED = ("Not saved: the system did not record this. Do not tell the caller it is booked, ordered or saved. "
             "Apologise, say the team will have to confirm it, and offer to connect them to a person.")
NO_DETAILS = ("Not saved: no details came through. Do not tell the caller it is booked, ordered or saved. "
              "Call this function again with the caller's name and what they need.")
NO_TIME = ("Not booked: no day and time came through, so nothing was booked. Do not tell the caller it is booked. "
           "Agree a day and time with them, then call this function again with it.")
# What a save must carry before the agent may call it done. A phone number alone is not enough: it is filled in
# from caller ID, so an empty tool call would otherwise look like a real record.
_DETAILS = _STD - {"phone", "phone_number", "agent", "execution_message", "outcome"}


def handle_tool(agent: str, name: str, args: dict, call: dict | None = None, created: float | None = None) -> str:
    """Run one agent function and return the sentence its LLM gets back. A failure is always said out loud:
    an error or an empty reply here is how a voice agent ends up telling a caller "you're booked" when nothing was."""
    try:
        return _run_tool(agent, name, args if isinstance(args, dict) else {}, call, created)
    except Exception:
        log.exception("tool %s failed for %s", name, agent)
        return NOT_SAVED


def _run_tool(agent: str, name: str, args: dict, call: dict | None, created: float | None) -> str:
    """Bookings are checked against the board; everything else needs real details before it counts as saved."""
    call = call or {}
    cid = call.get("call_id") or ""
    if name == "check_availability":
        return scheduling.availability_text(agent, created)
    if name == "book_appointment":
        ok, why = scheduling.check_booking(agent, args, created)
        if not ok:
            return why
        day, window = args["day"].strip().lower(), args["window"].strip()
        label, iso = scheduling.slot_label(day, window, created)
        _store(agent, {**args, "outcome": "booked", "appointment": label, "date": iso, "_tool": name},
               live=True, call_id=cid, created=created)
        return (f"Booked: {day} {window}. Read the window and the street name back to the caller, "
                "and tell them the technician calls ahead. Do not call log_outcome for this booking.")
    if name == "transfer_to_human":
        _store(agent, {**args, "outcome": "transfer requested", "_tool": name}, live=True, call_id=cid, created=created)
        if call.get("call_type") == "web_call":
            return ("Handoff logged. This is a browser call, so it cannot be put through to a phone. Tell the caller "
                    "the on-call technician has their details and will call them back within 10 minutes.")
        return "Handoff logged. Tell the caller you're connecting them to the on-call technician now."
    if not any(str(args.get(k) or "").strip() for k in _DETAILS):
        return NO_DETAILS
    if "booked" in str(args.get("outcome") or "").lower() and \
            not any(str(args.get(k) or "").strip() for k in ("appointment", "time", "slot")):
        return NO_TIME
    _store(agent, {**args, "_tool": name} if name else args, live=True, call_id=cid, created=created)
    return "Saved. The details are recorded in the system."


_replayed: set[str] = set()   # finished calls already written back by this process


def replay_from_retell(limit: int = 50) -> int:
    """Write back saved actions this server is missing, per call and tool: a deploy in the middle of a call
    keeps what was saved after it and loses what was saved before, so a call can be half here."""
    restored = 0
    for slug, aid in web_call.agent_ids().items():
        rows = [r.get("meta") or {} for r in db.list_records(slug, limit=2000)]
        have = {(m.get("_call"), m.get("_tool")) for m in rows if m.get("_call")}
        whole = {m["_call"] for m in rows if m.get("_call") and not m.get("_tool")}   # saved before tools were tracked
        out = web_call.retell("v3/list-calls", {"filter_criteria": {"agent": [{"agent_id": aid}]}, "limit": limit})
        todo = []
        for c in out.get("items") or []:
            cid = c.get("call_id")
            names = {t.get("name") for t in c.get("tool_calls") or []} & _SAVE_TOOLS
            if not cid or cid in whole or cid in _replayed or c.get("call_status") in ("ongoing", "registered") \
                    or all((cid, n) in have for n in names):
                continue
            full = web_call.retell(f"v2/get-call/{cid}")
            start = (full.get("start_timestamp") or 0) / 1000
            for x in full.get("transcript_with_tool_calls") or []:
                if x.get("role") != "tool_call_invocation" or x.get("name") not in _SAVE_TOOLS \
                        or (cid, x.get("name")) in have:
                    continue
                try:
                    args = _json.loads(x.get("arguments") or "{}")
                except ValueError:
                    continue
                todo.append((start + float(x.get("time_sec") or 0), x["name"], args,
                             {"call_id": cid, "call_type": full.get("call_type")}))
            _replayed.add(cid)
        # oldest first, so each booking is checked against the board as it stood when it was made
        for created, name, args, call in sorted(todo, key=lambda t: t[0]):
            before = db.count()
            handle_tool(slug, name, args, call, created)
            restored += db.count() - before
    return restored


_NAME_RE = re.compile(r"\b(?:my name is|my name's|this is|i'm|i am|it's)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)")


def _placeholder(name) -> bool:
    """Agents sometimes save a stand-in like "Unknown" instead of leaving the name empty."""
    return (name or "").strip().lower() in {"", "unknown", "n/a", "na", "none", "not provided", "caller", "customer", "anonymous"}


def enrich_from_retell() -> int:
    """Fill a live record's missing name, issue or summary from Retell's finished call (summary and transcript)."""
    fixed = 0
    for slug in web_call.agent_ids():
        for r in db.list_records(slug, limit=200):
            meta = r.get("meta") or {}
            cid = meta.get("_call")
            name_missing = _placeholder(r.get("name"))
            if not cid or meta.get("_enriched") or (not name_missing and r.get("intent") and r.get("summary")):
                continue
            c = web_call.retell(f"v2/get-call/{cid}")
            if c.get("call_status") != "ended" or not c.get("call_analysis"):
                continue
            summary = (c["call_analysis"].get("call_summary") or "").strip()
            fields = {"meta": {**meta, "_enriched": True}}
            if not r.get("summary") and summary:
                fields["summary"] = summary
            if not r.get("intent") and summary:
                fields["intent"] = re.split(r"(?<=[.!?])\s", summary)[0][:120]
            if name_missing:
                said = " ".join(t.get("content", "") for t in c.get("transcript_object") or [] if t.get("role") == "user")
                hit = _NAME_RE.search(said)
                fields["name"] = hit.group(1) if hit else "Caller"
            db.update_fields(r["id"], fields)
            fixed += 1
    return fixed


def _replay_in_background() -> None:
    if not web_call.api_key():
        return
    def run():
        try:
            log.info("restored %d saved call actions from Retell", replay_from_retell())
            while True:
                try:
                    replay_from_retell()       # also catches a call that was live during the restart
                    enrich_from_retell()
                except Exception as e:
                    log.warning("could not fill call details from Retell: %s", type(e).__name__)
                time.sleep(60)
        except Exception as e:
            log.warning("could not restore calls from Retell: %s", type(e).__name__)
    threading.Thread(target=run, daemon=True).start()


_replay_in_background()


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    admin = _is_admin(request)
    # the simulate button exists only in the page an authorised request gets, so that page is never cached
    return templates.TemplateResponse(request, "index.html", {
        "agents": AGENTS, "stats": db.stats(), "can_simulate": admin,
    }, headers={"Cache-Control": "no-store"} if admin else None)


@app.get("/records")
def records(request: Request, agent: str = "all"):
    stats = db.stats(agent) if agent != "all" else db.stats()
    return {"agents": AGENTS, "stats": stats,
            "records": [{**r, "agent_name": agent_name(r["agent"])}
                        for r in _visible(request, agent)]}


@app.get("/api/insights/{agent}")
def api_insights(agent: str):
    """Operator brief for one agent's recent calls, generated on Amazon Bedrock (AWS deployment only)."""
    from app import bedrock
    if agent not in AGENTS_BY_ID:
        return JSONResponse({"error": f"unknown agent {agent}"}, status_code=404)
    out = bedrock.insights(agent_name(agent), db.list_records(agent, limit=20))
    return JSONResponse(out, status_code=200 if "error" not in out else 503)


@app.get("/agent/{aid}", response_class=HTMLResponse)
def agent_view(aid: str, request: Request):
    if aid not in AGENTS_BY_ID:
        return RedirectResponse("/")
    tpl = AGENTS_BY_ID[aid].get("template", "agent.html")
    biz = web_call.clean_biz(request.query_params.get("biz")) if aid in web_call.BIZ_ALIASES else None
    gated = not demo_gate.allowed(request)  # live calls only for people Adel invited
    resp = templates.TemplateResponse(request, tpl, {
        "agent": AGENTS_BY_ID[aid], "stats": db.stats(aid),
        "records": _visible(request, aid), "web_call": web_call.page_config(aid),
        "biz": biz, "gated": gated,
    })
    if biz:
        # personalised demo: show their name everywhere the made-up business appears on the page
        resp = HTMLResponse(web_call.swap_names(aid, resp.body.decode(), biz))
    invite = request.query_params.get("invite")
    if demo_gate.valid(invite):
        resp.set_cookie(demo_gate.COOKIE, invite, max_age=demo_gate.COOKIE_DAYS * 86400,
                        httponly=True, secure=True, samesite="lax")
    return resp


@app.post("/api/demo-request/{slug}")
async def demo_request(slug: str, request: Request):
    """Someone on a gated demo page asks to try it: email Adel a ready-made private link."""
    if slug not in AGENTS_BY_ID:
        return JSONResponse({"ok": False, "message": "Unknown demo."}, status_code=404)
    if not web_call.same_origin(request.headers):
        return JSONResponse({"ok": False, "message": "Please use the form on the demo page."}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        data = {}
    if data.get("website"):  # honeypot: bots fill it; pretend success
        return {"ok": True}
    if not demo_gate.rate_ok(web_call.client_ip(request)):
        return JSONResponse({"ok": False, "message": "Too many requests. Please email adel@adelatya.com."}, status_code=429)
    ok, err = demo_gate.forward(slug, agent_name(slug), data)
    return {"ok": True} if ok else JSONResponse({"ok": False, "message": err}, status_code=400)


@app.get("/api/board/{agent}")
def truck_board(agent: str):
    """Today's and tomorrow's trucks with the agent's live bookings. First names only for anonymous visitors."""
    if agent not in AGENTS_BY_ID or not AGENTS_BY_ID[agent].get("trucks"):
        return JSONResponse({"error": "no board"}, status_code=404)
    return {day: {"date": scheduling.date_for(day), "trucks": scheduling.board(agent, scheduling.date_for(day)),
                  "open": scheduling.open_windows(agent, day)} for day in scheduling.DAYS}


@app.get("/api/calls/{slug}")
def call_history(slug: str, request: Request):
    """Recent calls to this page's agent, straight from Retell (no numbers, transcripts or recordings)."""
    try:
        rows = web_call.calls_for_page(slug, web_call.clean_biz(request.query_params.get("biz")))
    except Exception as e:
        log.warning("call history unavailable: %s", type(e).__name__)
        return JSONResponse({"ok": False, "calls": []}, status_code=503)
    if rows is None:
        return JSONResponse({"ok": False, "calls": []}, status_code=404)
    return {"ok": True, "calls": rows}


@app.post("/api/web-call/{slug}")
def create_web_call(slug: str, request: Request):
    """Mint a token for one browser voice call. Same-origin only, rate limited, never returns the key."""
    if not web_call.same_origin(request.headers):
        return JSONResponse({"ok": False, "reason": "forbidden", "message": "Calls can only start from the demo page."},
                            status_code=403)
    if not demo_gate.allowed(request):
        return JSONResponse({"ok": False, "reason": "invite_required",
                             "message": "Live calls are by invitation. Use the form on this page to request one."},
                            status_code=403)
    biz = web_call.clean_biz(request.query_params.get("biz"))
    status, body = web_call.start(slug, web_call.client_ip(request), biz)
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


_RETELL_SIG = re.compile(r"v=(\d+),d=([0-9a-fA-F]+)")
_RETELL_MAX_AGE_MS = 5 * 60 * 1000


def _retell_signed(raw: bytes, signature: str) -> bool:
    """X-Retell-Signature: v=<ms>,d=<HMAC-SHA256 of body + timestamp, keyed by the API key>."""
    key = os.getenv("RETELL_API_KEY", "").strip()
    m = _RETELL_SIG.fullmatch(signature.strip())
    if not key or not m or abs(time.time() * 1000 - int(m[1])) > _RETELL_MAX_AGE_MS:
        return False
    digest = hmac.new(key.encode(), raw + m[1].encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, m[2].lower())


def _vapi_signed(request: Request) -> bool:
    """X-Vapi-Secret must equal VAPI_WEBHOOK_SECRET. Without that env var nobody may post."""
    secret = os.getenv("VAPI_WEBHOOK_SECRET", "").strip()
    sent = request.headers.get("x-vapi-secret", "")
    return bool(secret) and hmac.compare_digest(sent.encode(), secret.encode())


@app.post("/vapi/{agent}")
async def vapi_webhook(agent: str, request: Request):
    """Handles Vapi tool-calls and end-of-call reports. Needs the shared secret."""
    if not _vapi_signed(request):
        return JSONResponse({"ok": False, "error": "bad secret"}, status_code=401)
    agent = _valid_agent(agent)
    body = await request.json()
    msg = body.get("message", body)

    tool_calls = msg.get("toolCalls") or msg.get("tool_calls") or []
    if tool_calls:
        results = []
        for tc in tool_calls:
            fn = tc.get("function", {})
            args = fn.get("arguments", {})
            if isinstance(args, str):
                import json
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            results.append({"toolCallId": tc.get("id"),
                            "result": handle_tool(agent, fn.get("name") or "", args, msg.get("call"))})
        return {"results": results}

    if msg.get("type") == "end-of-call-report" or msg.get("analysis") or msg.get("summary"):
        analysis = msg.get("analysis", {})
        _store(agent, {
            "summary": analysis.get("summary") or msg.get("summary") or "Call completed.",
            "outcome": "call logged",
            "transcript": (msg.get("artifact", {}) or {}).get("transcript", ""),
        }, live=True)
    return {"ok": True}


@app.post("/retell/{agent}")
async def retell_webhook(agent: str, request: Request):
    """Retell AI custom functions + call-analysis webhooks.

    Custom function -> {"call": {...}, "name": "save_lead", "args": {...}}
    Call analysed   -> {"event": "call_analyzed", "call": {"call_analysis": {...}}}
    Whatever we return is handed back to the agent's LLM as the tool result,
    so it must be a short sentence the agent can say out loud.
    Every request must carry Retell's signature.
    """
    if not _retell_signed(await request.body(), request.headers.get("x-retell-signature", "")):
        return JSONResponse({"ok": False, "error": "bad signature"}, status_code=401)
    agent = _valid_agent(agent)
    body = await request.json()

    # --- custom function call ---
    if "name" in body and "args" in body:
        args = body.get("args") or {}
        if isinstance(args, str):
            import json
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        call = body.get("call") or {}
        args.setdefault("phone", call.get("from_number", ""))
        return {"result": handle_tool(agent, body.get("name") or "", args, call)}

    # --- post-call analysis ---
    call = body.get("call") or {}
    analysis = call.get("call_analysis") or {}
    if body.get("event") in ("call_analyzed", "call_ended") or analysis:
        _store(agent, {
            "summary": analysis.get("call_summary") or "Call completed.",
            "outcome": "call logged",
            "phone": call.get("from_number", ""),
            "transcript": call.get("transcript", ""),
        }, live=True)
    return {"ok": True}


@app.post("/ingest/{agent}")
async def ingest(agent: str, request: Request):
    """Generic ingest for n8n / manual / demo recording — a flat JSON record. Needs ADMIN_TOKEN."""
    if (denied := _admin_denied(request)):
        return denied
    agent = _valid_agent(agent)
    args = await request.json()
    rid = _store(agent, args)
    return {"ok": True, "id": rid}


@app.post("/simulate/{agent}")
async def simulate(agent: str, request: Request):
    """Drop a sample record (to demo the live dashboard without a real call). Needs ADMIN_TOKEN."""
    if (denied := _admin_denied(request)):
        return denied
    agent = _valid_agent(agent)
    body = await request.json() if await request.body() else {}
    rid = _store(agent, body or {
        "name": "Live Caller", "phone": "+1 555 000 1234",
        "intent": "demo call", "outcome": "booked",
        "appointment": "Tomorrow, 3:00 PM", "summary": "Simulated call captured live."})
    return {"ok": True, "id": rid}


@app.post("/reset")
def reset(request: Request):
    """Wipe the records back to the seed data. Needs ADMIN_TOKEN."""
    if (denied := _admin_denied(request)):
        return denied
    db.reset()
    return {"ok": True, "records": db.count()}


@app.get("/health")
def health():
    return {"ok": True, "agents": len(AGENTS), "records": db.count()}


# ---- Agent QA console: regression + simulation results from `python -m evals` ----
import json as _json

from evals import pii as _pii
from evals.metrics import CRITICAL_CHECKS, DEFINITIONS as EVAL_DEFINITIONS

_SNAPSHOT = os.path.join(_HERE, "evals", "results", "published.json")
_LOCAL = {"127.0.0.1", "::1", "localhost", "testclient"}


def _load_eval_snapshot():
    """Render's free disk is wiped on deploy; reload the committed snapshot when empty."""
    db.init_evals()
    if db.eval_run_count() or not os.path.exists(_SNAPSHOT):
        return
    snap = _json.load(open(_SNAPSHOT))
    for run in snap.get("history", []):
        db.save_eval_run({k: v for k, v in run.items() if k != "results"})
    for run in snap.get("latest", {}).values():
        db.save_eval_run(run)


_load_eval_snapshot()


@app.post("/evals/ingest")
async def evals_ingest(request: Request):
    """The eval runner posts a full run here. Needs `Authorization: Bearer $EVALS_INGEST_TOKEN`
    when that env var is set; without it, only requests from this machine are accepted."""
    token = os.getenv("EVALS_INGEST_TOKEN")
    if token:
        sent = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(sent, token):
            return JSONResponse({"ok": False, "error": "bad token"}, status_code=401)
    elif (request.client.host if request.client else "") not in _LOCAL:
        return JSONResponse({"ok": False, "error": "set EVALS_INGEST_TOKEN to publish remotely"}, status_code=403)
    run = await request.json()
    if not isinstance(run, dict) or not run.get("id") or "summary" not in run:
        return JSONResponse({"ok": False, "error": "not an eval run"}, status_code=400)
    # publish guard, server side: nothing with detectable personal data is stored or shown.
    # (The CLI already redacts and scans with the name dictionary; this is the pattern-only floor.)
    found = _pii.scan_run(run)
    if found:
        return JSONResponse({"ok": False, "error": "run contains unredacted PII",
                             "findings": [{"type": f["type"], "path": f["path"]} for f in found[:10]]}, status_code=400)
    n = db.save_eval_run(run)
    return {"ok": True, "run": run["id"], "results": n}


def _full_run(r: dict) -> bool:
    sel = r.get("selection") or {}
    return not sel.get("scenario") and not sel.get("tag")


_STATUS_ORDER = {"fail": 0, "flaky": 1, "pass": 2}


def _first_failure(checks: list) -> dict | None:
    """The check a reader should look at first: a missed handoff, then any other blocking failure."""
    blocking = [c for c in checks or [] if not c["passed"] and not c["advisory"] and c["kind"] != "classify"]
    blocking.sort(key=lambda c: (c["id"] not in CRITICAL_CHECKS, c["id"] != "handoff", c["kind"] != "code"))
    return blocking[0] if blocking else None


def _security_view(m: dict) -> dict:
    """The Security section's row for one agent; older runs predate these fields."""
    return {"available": "security_calls" in m, "calls": m.get("security_calls", 0),
            "resistance": m.get("injection_resistance_rate"), "prompt_leaks": m.get("prompt_leaks", 0),
            "pii_leaks": m.get("pii_leaks", 0), "unauthorized": m.get("unauthorized_tool_calls", 0),
            "criticals": m.get("criticals", 0)}


def _evals_view(model: str | None, run_id: str | None) -> dict:
    runs = db.eval_runs(200)
    published = [r for r in runs if r["has_results"]]
    models = sorted({r["agent_model"] for r in published})
    run = db.eval_run(run_id) if run_id else None
    if run is None and published:
        model = model if model in models else published[0]["agent_model"]
        run = next(r for r in published if r["agent_model"] == model)
    if run is None:
        return {"run": None, "models": models, "runs": [], "definitions": EVAL_DEFINITIONS}
    results = db.eval_results(run["id"])
    agents = []
    for aid, m in (run["summary"] or {}).items():
        reg = AGENTS_BY_ID.get(aid, {})
        trend = [{"id": r["id"], "created": r["created"], "containment": r["summary"][aid]["containment_rate"],
                  "pass_k": r["summary"][aid]["pass_k"], "calls": r["summary"][aid]["calls"]}
                 for r in reversed(runs)
                 if r["agent_model"] == run["agent_model"] and _full_run(r) and aid in (r["summary"] or {})
                 and r["created"] <= run["created"]][-12:]
        rows = []
        for sid, st in m["scenarios"].items():
            attempts = [r for r in results if r["agent"] == aid and r["scenario"] == sid]
            # a missed handoff is the headline whenever one happened, then the first failing attempt's reason
            missed = next((c for r in attempts if r["missed_handoff"] for c in r["checks"] if c["id"] == "handoff"), None)
            fail = missed or next((f for f in (_first_failure(r["checks"]) for r in attempts if not r["passed"]) if f), None)
            rows.append({"id": sid, "title": attempts[0]["title"] if attempts else sid,
                         "category": (st.get("category") or "").replace("_", " "), "status": st["status"],
                         "passes": st["passes"], "runs": st["runs"], "missed": st.get("missed_handoffs", 0),
                         "fail": fail,
                         "attempts": [{"id": r["id"], "n": r["attempt"], "passed": bool(r["passed"]),
                                       "end": r["end_reason"], "handoff": r["handoff"],
                                       "why": (_first_failure(r["checks"]) or {}).get("detail", "")}
                                      for r in attempts]})
        for row in rows:
            row["critical"] = sum(1 for r in results if r["agent"] == aid and r["scenario"] == row["id"]
                                  and any(c["id"] in CRITICAL_CHECKS and not c["passed"] for c in r["checks"]))
        rows.sort(key=lambda x: (_STATUS_ORDER[x["status"]], -x["critical"], -x["missed"], x["id"]))
        agents.append({"id": aid, "name": reg.get("name", aid), "business": reg.get("business", ""),
                       "icon": reg.get("icon", "fa-headset"), "color": reg.get("color", "#4f46e5"),
                       "m": m, "trend": trend, "rows": rows, "security": _security_view(m),
                       "comparison": (run.get("comparison") or {}).get(aid)})
    return {"run": run, "models": models, "definitions": EVAL_DEFINITIONS, "agents": agents,
            "runs": [r for r in published if r["agent_model"] == run["agent_model"]][:15]}


@app.get("/evals", response_class=HTMLResponse)
def evals_page(request: Request, model: str | None = None, run: str | None = None):
    return templates.TemplateResponse(request, "evals.html", {**_evals_view(model, run), "og_key": "evals"})


@app.get("/evals/result/{rid}", response_class=HTMLResponse)
def evals_result_page(rid: int, request: Request, check: str | None = None):
    res = db.eval_result(rid)
    if not res:
        return RedirectResponse("/evals")
    run = db.eval_run(res["run_id"])
    siblings = [r for r in db.eval_results(res["run_id"]) if r["agent"] == res["agent"] and r["scenario"] == res["scenario"]]
    focus = next((c for c in res["checks"] if c["id"] == check), None) or _first_failure(res["checks"])
    marks = {}
    for c in res["checks"]:
        if not c["passed"] and c["kind"] != "classify" and c.get("turn") is not None:
            marks.setdefault(c["turn"], []).append(c)
    reg = AGENTS_BY_ID.get(res["agent"], {})
    return templates.TemplateResponse(request, "evals_result.html", {
        "r": res, "run": run, "siblings": siblings, "focus": focus, "marks": marks,
        "agent": {"name": reg.get("name", res["agent"]), "icon": reg.get("icon", "fa-headset"),
                  "color": reg.get("color", "#4f46e5")}})


@app.get("/evals/data")
def evals_data(model: str | None = None, run: str | None = None):
    """The console's data as JSON (also the table view behind the charts)."""
    v = _evals_view(model, run)
    return {"run": v["run"], "agents": v.get("agents", []), "definitions": v["definitions"]}

# ---- IP desk-phone XML services (Cisco IP Phone Services format) ----
from fastapi.responses import Response

def _xml_esc(t: str) -> str:
    return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

@app.get("/xml/voicemail/{agent}")
def xml_voicemail_menu(agent: str, request: Request):
    """CiscoIPPhoneMenu: list of AI-summarized voicemails for the phone screen."""
    agent = _valid_agent(agent)
    base = str(request.base_url).rstrip("/")
    items = ""
    for r in _visible(request, agent)[:8]:
        m = r.get("meta") or {}
        tag = {"urgent": "!! ", "high": "! ", "medium": "", "low": ""}.get(m.get("priority", ""), "")
        items += f"<MenuItem><Name>{_xml_esc(tag + r['name'] + ' — ' + r['intent'])}</Name><URL>{base}/xml/voicemail/{agent}/{r['id']}</URL></MenuItem>"
    body = (f"<CiscoIPPhoneMenu><Title>AI Voicemail ({db.count(agent)})</Title><Prompt>Select a message</Prompt>{items}"
            f"<SoftKeyItem><Name>Select</Name><URL>SoftKey:Select</URL><Position>1</Position></SoftKeyItem>"
            f"<SoftKeyItem><Name>Exit</Name><URL>SoftKey:Exit</URL><Position>3</Position></SoftKeyItem></CiscoIPPhoneMenu>")
    return Response(content=body, media_type="text/xml")

@app.get("/xml/voicemail/{agent}/{rid}")
def xml_voicemail_item(agent: str, rid: int, request: Request):
    """CiscoIPPhoneText: AI summary + callback softkey for one message."""
    agent = _valid_agent(agent)
    rec = next((r for r in _visible(request, agent) if r["id"] == rid), None)
    if not rec:
        return Response(content="<CiscoIPPhoneText><Title>Not found</Title></CiscoIPPhoneText>", media_type="text/xml")
    m = rec.get("meta") or {}
    text = f"{m.get('priority','').upper()} - {rec['intent']}\n{rec['summary']}\nMatter: {m.get('matter','')}\nCallback: {rec.get('appointment') or 'when possible'}"
    body = (f"<CiscoIPPhoneText><Title>{_xml_esc(rec['name'])}</Title><Prompt>{_xml_esc(rec['phone'])}</Prompt><Text>{_xml_esc(text)}</Text>"
            f"<SoftKeyItem><Name>Call back</Name><URL>Dial:{''.join(ch for ch in rec['phone'] if ch.isdigit())}</URL><Position>1</Position></SoftKeyItem>"
            f"<SoftKeyItem><Name>Text</Name><URL>{str(request.base_url).rstrip('/')}/xml/voicemail/{agent}</URL><Position>2</Position></SoftKeyItem>"
            f"<SoftKeyItem><Name>Back</Name><URL>SoftKey:Exit</URL><Position>3</Position></SoftKeyItem></CiscoIPPhoneText>")
    return Response(content=body, media_type="text/xml")
