"""
community-ops-app — the web app. Routes only; the workflows live in
refunds.py and replies.py, the integrations in google.py and zoho.py.

Run:  uvicorn app.main:app --reload --port 8000   (or run.bat)
"""

import csv
import io
import json
import sqlite3
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler as fastapi_default_http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import course_master, google, migrate, refund_intake, refunds, replies, scheduler, tracker_app, zoho, zoho_sync
from .config import RF_CURRENCY, settings
from .db import get_conn, get_state, init_db
from .store import (MAIN_EDITABLE, MAIN_HEADERS, REFUND_CSV_HEADER, REFUND_EDITABLE, REFUND_HEADERS,
                    DUPLICATE_TRIGGER, REFUND_TRIGGER_OPTIONS, STATUS_FALLBACK, TICKET_CSV_HEADER, TRIGGER_FALLBACK, create_test_refund,
                    create_test_ticket, delete_refund, delete_ticket, is_internal, load_refund,
                    load_duplicates, load_refunds, load_ticket, load_tickets, move_refund_to_duplicates, parse_amount,
                    refund_csv_row, restore_duplicate,
                    save_main_fields, save_refund_fields, ticket_csv_row, write_refund)

init_db()


@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler.start()
    yield
    scheduler.stop()


HERE = Path(__file__).resolve().parent
app = FastAPI(title="Community Ops", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=settings.app_secret, same_site="lax",
                   https_only=settings.base_url.startswith("https"))
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
# Cache-busting query string for /static/style.css -- browsers cache CSS
# aggressively by URL, so a style.css edit alone (unlike an HTML template
# change) can silently keep serving a stale stylesheet to a returning
# visitor's browser (24 Sep 2026: exactly what broke the filter dropdowns
# for Kawal — new markup, old CSS). Tied to the file's own mtime so it only
# changes when the file actually does, and needs no manual bump.
STATIC_VERSION = str(int((HERE / "static" / "style.css").stat().st_mtime))
templates.env.globals.update(settings=settings, zoho_time=zoho.fmt_time, static_version=STATIC_VERSION)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

class User:
    def __init__(self, email: str, name: str):
        self.email = email
        self.name = name
        self.display = settings.authorized_senders.get(email.lower(), name)

    @property
    def can_edit(self) -> bool:
        """Anyone on an allowed domain can sign in and view (google.is_allowed);
        only an AUTHORIZED_SENDER may change anything — same list that already
        governed who could approve/send, now also gating inline edits and the
        admin sync buttons."""
        return self.email.lower() in settings.authorized_senders

    @property
    def is_superuser(self) -> bool:
        """The one account that may add a test entry or delete any entry —
        narrower than can_edit, which every AUTHORIZED_SENDER has (21 Sep 2026)."""
        return self.email.lower() == settings.superuser_email


def current_user(request: Request) -> User | None:
    s = request.session
    if s.get("email"):
        return User(s["email"], s.get("name", s["email"]))
    return None


def require_user(request: Request) -> User:
    u = current_user(request)
    if not u:
        raise HTTPException(status_code=307, headers={"Location": "/login?" + urlencode({"next": str(request.url.path)})})
    return u


def require_editor(u: User = Depends(require_user)) -> User:
    if not u.can_edit:
        raise HTTPException(status_code=403,
                            detail=f"{u.email} has view-only access. Ask an editor "
                                   f"({', '.join(sorted(settings.authorized_senders))}) to make this change.")
    return u


def require_superuser(u: User = Depends(require_user)) -> User:
    if not u.is_superuser:
        raise HTTPException(status_code=403,
                            detail=f"{u.email} cannot do this. Only {settings.superuser_email} "
                                   f"can add or delete entries.")
    return u


def gclient(u: User) -> google.GoogleClient:
    try:
        return google.GoogleClient(u.email)
    except google.GoogleError as e:
        raise HTTPException(status_code=307, headers={"Location": "/login?" + urlencode({"msg": str(e)})})


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    u = current_user(request)
    ctx.setdefault("user", u)
    ctx.setdefault("can_edit", bool(u and u.can_edit))
    ctx.setdefault("is_superuser", bool(u and u.is_superuser))
    ctx.setdefault("msg", request.query_params.get("msg", ""))
    ctx.setdefault("ok", request.query_params.get("ok", "") == "1")
    return templates.TemplateResponse(request, name, ctx)


@app.exception_handler(HTTPException)
async def _http_exception_handler(request: Request, exc: HTTPException):
    """Same as FastAPI's default, except a 403 (require_editor) gets a
    response shaped for whoever's asking — JSON for the inline-edit
    endpoints (their own JS expects {"ok", "msg"}, not an HTML page), the
    app's own error page for everything else — instead of a bare JSON
    {"detail": ...} body. Everything else (redirects, 404s) behaves exactly
    as before."""
    if exc.status_code == 403:
        if request.url.path.endswith("/cell"):
            return JSONResponse({"ok": False, "msg": str(exc.detail)}, status_code=403)
        resp = render(request, "error.html", error=str(exc.detail))
        resp.status_code = 403
        return resp
    return await fastapi_default_http_exception_handler(request, exc)


PAGE_SIZE = 300


def paginate(request: Request, rows: list) -> dict:
    """Slices rows for ?page=N (1-based) and returns what the template needs."""
    try:
        page = max(1, int(request.query_params.get("page", "1")))
    except ValueError:
        page = 1
    total = len(rows)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    start = (page - 1) * PAGE_SIZE
    return {"rows": rows[start:start + PAGE_SIZE], "total": total, "page": page, "pages": pages,
            "first": start + 1 if total else 0, "last": min(start + PAGE_SIZE, total)}


def back(url: str, msg: str, ok: bool) -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    return RedirectResponse(f"{url}{sep}{urlencode({'msg': msg, 'ok': '1' if ok else '0'})}", status_code=303)


def log_action(u: User, action: str, target: str, detail: str = "") -> None:
    """Records who did what, for the actions that leave no other trace --
    see audit_log's own comment in db.py for which ones and why."""
    with get_conn() as c:
        c.execute("INSERT INTO audit_log (at, actor, action, target, detail) VALUES (?,?,?,?,?)",
                 (datetime.now(settings.tz).isoformat(), u.email, action, target, detail))


def csv_response(header: list[str], rows: list[list], filename: str) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/login", response_class=HTMLResponse)
def login(request: Request):
    return render(request, "login.html", missing=settings.missing(),
                  next=request.query_params.get("next", "/"))


@app.get("/auth/google")
def auth_google(request: Request):
    state = google.new_state()
    request.session["oauth_state"] = state
    request.session["next"] = request.query_params.get("next", "/")
    return RedirectResponse(google.auth_url(state))


@app.get("/auth/callback")
def auth_callback(request: Request):
    if request.query_params.get("state") != request.session.get("oauth_state"):
        return back("/login", "Sign-in state mismatch — try again.", False)
    if "error" in request.query_params:
        return back("/login", "Google refused: " + request.query_params["error"], False)
    try:
        ident = google.exchange_code(request.query_params["code"])
    except google.GoogleError as e:
        return back("/login", str(e), False)
    allowed, why = google.is_allowed(ident["email"])
    if not allowed or not ident["email_verified"]:
        return back("/login", why or "Email not verified by Google.", False)
    google.save_user(ident["email"], ident["name"], ident["refresh_token"],
                     ident["access_token"], ident["expires_in"])
    request.session.clear()
    request.session["email"] = ident["email"]
    request.session["name"] = ident["name"]
    return RedirectResponse(request.session.pop("next", "/") or "/", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# ---------------------------------------------------------------------------
# Home
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def home(request: Request, u: User = Depends(require_user)):
    rf = load_refunds()
    tk = load_tickets()
    return render(request, "home.html",
                  refund_pending=sum(1 for r in rf if r.pending),
                  refund_new=sum(1 for r in rf if not r.trigger and not r.sent),
                  refund_total=len(rf),
                  reply_pending=sum(1 for t in tk if t.pending),
                  reply_total=len(tk))


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

def _ticket_status(sent_at: str, trigger: str) -> str:
    if sent_at:
        return "sent"
    if (trigger or "").strip().upper() == "NA":
        return "na"
    return "pending"


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, u: User = Depends(require_superuser)):
    """Two read-only breakdowns (Ticket replies, Refunds) on one tab, each
    with its own day/month filter. All aggregation happens client-side —
    both tables are small enough (low thousands of rows) to ship whole and
    filter/recompute instantly in JS rather than round-tripping to the
    server on every filter change."""
    with get_conn() as c:
        tickets = c.execute("SELECT created_at, course, category, trigger_value, sent_at, "
                            "brand, owner, zoho_status FROM tickets").fetchall()
        refunds = c.execute("SELECT timestamp_at, community, amount FROM refunds").fetchall()

    ticket_data = []
    for t in tickets:
        day = (t["created_at"] or "")[:10]
        if not day:
            continue
        ticket_data.append({"day": day, "month": day[:7],
                            "course": t["course"].strip() if t["course"] else "(blank)",
                            "category": t["category"].strip() if t["category"] else "(uncategorised)",
                            "status": _ticket_status(t["sent_at"], t["trigger_value"]),
                            "brand": t["brand"].strip() if t["brand"] else "(blank)",
                            "agent": t["owner"].strip() if t["owner"] else "(unassigned)",
                            "zohoStatus": t["zoho_status"].strip() if t["zoho_status"] else "(blank)"})

    refund_data = []
    for r in refunds:
        day = (r["timestamp_at"] or "")[:10]
        if not day:
            continue
        refund_data.append({"day": day, "month": day[:7],
                            "group": r["community"].strip() if r["community"] else "(blank)",
                            "amount": parse_amount(r["amount"])})

    def to_json(data: list) -> str:
        return json.dumps(data).replace("</", "<\\/")

    return render(request, "dashboard.html", currency=RF_CURRENCY,
                  tickets_json=to_json(ticket_data), refunds_json=to_json(refund_data))


# ---------------------------------------------------------------------------
# Refunds
# ---------------------------------------------------------------------------

def _filtered_refunds(request: Request, is_superuser: bool = False) -> tuple[list, str, str]:
    """Same view/search filtering refunds_list applies, factored out so the
    CSV export ("download all filtered") sees exactly the rows the list page
    would show, not the unfiltered table.

    view=stale (superuser only, 29 Sep 2026): every NOT-YET-EMAILED row whose
    Source Key no longer has a matching row in Refund_Clean — the cleanup
    view for rows an earlier column-misalignment bug inserted that have
    since been removed from the sheet itself. Costs a live Sheets API call
    (refund_intake.sheet_keys()), so it's not exposed to a non-superuser;
    request it without superuser and it silently falls back to "open"."""
    view = request.query_params.get("view", "open")
    if view == "stale" and not is_superuser:
        view = "open"
    q = request.query_params.get("q", "").strip().lower()
    rows = load_refunds()
    if view == "open":
        rows = [r for r in rows if not r.sent]
    elif view == "sent":
        rows = [r for r in rows if r.sent]
    elif view == "stale":
        valid_keys = refund_intake.sheet_keys()
        rows = [r for r in rows if not r.sent and r.key not in valid_keys]
    if q:
        rows = [r for r in rows if q in (r.name + " " + r.email + " " + r.community + " " + r.phone).lower()]
    rows.reverse()
    return rows, view, q


BLANK_VALUE = "__blank__"
REFUND_TEXT_FILTERS = [("f_name", "Name", "name"), ("f_email", "Email", "email"),
                       ("f_phone", "Phone / contact number", "phone"), ("f_funnel", "Funnel", "funnel")]
REFUND_MULTI_FILTERS = [("ffinal", "Funnel final"), ("fgroup", "Group"), ("fbrand", "Brand"),
                        ("fdup", "Original / Duplicate")]


def _refund_filters(request: Request) -> dict:
    """Refunds filters (3 Dec 2026): text boxes for name / email / phone /
    funnel (contains, case-insensitive), a Submitted from-to date range, and
    tick-lists for funnel final / group / brand / original-duplicate. Every
    filter that is filled in applies at once (AND between filters, OR within
    one tick-list); an empty filter means "no restriction"."""
    qp = request.query_params
    f = {key: qp.get(key, "").strip() for key, _label, _attr in REFUND_TEXT_FILTERS}
    f["dfrom"] = qp.get("dfrom", "").strip()
    f["dto"] = qp.get("dto", "").strip()
    for key, _label in REFUND_MULTI_FILTERS:
        f[key] = [v for v in qp.getlist(key)]
    return f


def _refund_filters_qs(f: dict) -> str:
    parts = [f"&{k}={quote(f[k])}" for k, _l, _a in REFUND_TEXT_FILTERS if f[k]]
    parts += [f"&{k}={quote(f[k])}" for k in ("dfrom", "dto") if f[k]]
    for k, _label in REFUND_MULTI_FILTERS:
        parts += [f"&{k}={quote(v)}" for v in f[k]]
    return "".join(parts)


def _refund_field(r, key: str) -> str:
    return {"ffinal": r.funnel_final, "fgroup": r.community, "fbrand": r.brand, "fdup": r.dup_status}[key]


def _apply_refund_filters(rows: list, f: dict) -> list:
    for key, _label, attr in REFUND_TEXT_FILTERS:
        needle = f[key].lower()
        if needle:
            rows = [r for r in rows if needle in str(getattr(r, attr)).lower()]
    for key in ("dfrom", "dto"):
        try:
            f[key + "_d"] = date.fromisoformat(f[key]) if f[key] else None
        except ValueError:
            f[key + "_d"] = None
    lo, hi = f["dfrom_d"], f["dto_d"]
    if lo or hi:
        def day(r):
            return datetime.fromtimestamp(r.timestamp_ms / 1000, settings.tz).date() if r.timestamp_ms else None
        rows = [r for r in rows if (d := day(r)) and (not lo or d >= lo) and (not hi or d <= hi)]
    for key, _label in REFUND_MULTI_FILTERS:
        if f[key]:
            wanted = {("" if v == BLANK_VALUE else v) for v in f[key]}
            rows = [r for r in rows if _refund_field(r, key) in wanted]
    return rows


def _refund_filter_options() -> dict:
    """Every value that exists today for each tick-list, with counts."""
    all_rows = load_refunds()
    out = {}
    for key, _label in REFUND_MULTI_FILTERS:
        counts: dict[str, int] = {}
        for r in all_rows:
            v = _refund_field(r, key)
            counts[v] = counts.get(v, 0) + 1
        out[key] = [{"value": (v or BLANK_VALUE), "label": (v or "(blank)"), "n": n}
                    for v, n in sorted(counts.items(), key=lambda kv: (kv[0] == "", kv[0].lower()))]
    return out


@app.get("/refunds", response_class=HTMLResponse)
def refunds_list(request: Request, u: User = Depends(require_user)):
    rows, view, q = _filtered_refunds(request, is_superuser=u.is_superuser)
    f = _refund_filters(request)
    rows = _apply_refund_filters(rows, f)
    active = (sum(1 for k, _l, _a in REFUND_TEXT_FILTERS if f[k]) + (1 if (f["dfrom"] or f["dto"]) else 0)
              + sum(1 for k, _l in REFUND_MULTI_FILTERS if f[k]))
    return render(request, "refunds.html", view=view, q=q, headers=REFUND_HEADERS,
                  trigger_options=REFUND_TRIGGER_OPTIONS,
                  f=f, filters_qs=_refund_filters_qs(f), filters_active=active,
                  text_filters=REFUND_TEXT_FILTERS, multi_filters=REFUND_MULTI_FILTERS,
                  filter_options=_refund_filter_options(), blank_value=BLANK_VALUE,
                  **paginate(request, rows))


@app.get("/refunds/export.csv")
def refunds_export(request: Request, u: User = Depends(require_editor)):
    """?scope=page exports just the current page (same slice paginate() would
    show); anything else exports every row matching the current view/search.
    Superuser only from 24 Sep 2026; opened to every editor on 3 Dec 2026 so
    the agents who work the refunds can download their filtered rows (delete
    stays superuser-only)."""
    rows, view, _ = _filtered_refunds(request, is_superuser=u.is_superuser)
    rows = _apply_refund_filters(rows, _refund_filters(request))
    if request.query_params.get("scope") == "page":
        rows = paginate(request, rows)["rows"]
    stamp = datetime.now(settings.tz).strftime("%Y%m%d-%H%M")
    log_action(u, "refunds_export", f"view={view}", f"{len(rows)} row(s)")
    return csv_response(REFUND_CSV_HEADER, [refund_csv_row(r) for r in rows], f"refunds-{view}-{stamp}.csv")


@app.post("/refunds/export-selected.csv")
def refunds_export_selected(ids: list[int] = Form([]), u: User = Depends(require_editor)):
    if not ids:
        return back("/refunds", "No rows selected to download.", False)
    id_set = set(ids)
    rows = [r for r in load_refunds() if r.row in id_set]
    stamp = datetime.now(settings.tz).strftime("%Y%m%d-%H%M")
    log_action(u, "refunds_export_selected", f"{len(rows)} row(s)", ", ".join(str(r.row) for r in rows))
    return csv_response(REFUND_CSV_HEADER, [refund_csv_row(r) for r in rows], f"refunds-selected-{stamp}.csv")


@app.post("/refunds/bulk-delete")
def refunds_bulk_delete(ids: list[int] = Form([]), u: User = Depends(require_superuser)):
    if not ids:
        return back("/refunds", "No rows selected to delete.", False)
    n = 0
    for i in ids:
        r = load_refund(i)
        if r and delete_refund(i):
            log_action(u, "refund_delete", f"row {i}", f"{r.name} <{r.email}> {r.community} {r.amount}")
            n += 1
    return back("/refunds", f"Deleted {n} row(s).", True)


def _apply_refund_trigger(g: google.GoogleClient, u: User, row: int, value: str) -> tuple[str, bool]:
    """The trigger field set from the app. "Yes" on an unsent row SENDS;
    anything else is just recorded. `g` is only needed for the send path,
    which drives the finance-team handoff."""
    r = load_refund(row)
    if not r:
        return f"Row {row} is empty", False
    if value.lower() == DUPLICATE_TRIGGER.lower():
        if not move_refund_to_duplicates(row, u.email):
            return f"Row {row} could not be moved.", False
        log_action(u, "refund_duplicate", f"row {row}", f"{r.name} <{r.email}> {r.community} {r.amount}")
        return (f"Row {row} ({r.name}) moved to the Duplicate tab"
                + (" — it had already been emailed; that record moved with it." if r.sent else "."), True)
    if value.lower() == "yes" and not r.sent:
        first, second = refunds.approve(g, row, u.display, u.email)
        msg = "Learner: " + first.message + (f" · Team: {second.message}" if second else "")
        return msg, first.ok and (second is None or second.ok)
    if value != r.trigger:
        write_refund(row, "trigger", value)
        return f'Row {row}: Trigger set to "{value or "(blank)"}"' + (" — already sent, nothing re-sent." if r.sent else "."), True
    return f"Row {row}: no change.", True


@app.post("/refunds/{row}/cell")
def refund_cell(row: int, field: str = Form(...), value: str = Form(""), u: User = Depends(require_editor)):
    """Inline edit from the list (community). Never sends."""
    if field not in REFUND_EDITABLE or field == "trigger":
        return JSONResponse({"ok": False, "msg": "not editable"}, status_code=400)
    written = save_refund_fields(row, {field: value.strip()})
    return JSONResponse({"ok": True, "msg": ("saved " + ", ".join(written)) if written else "no change"})


@app.post("/refunds/{row}/community")
def refund_community(row: int, value: str = Form(""), u: User = Depends(require_editor)):
    written = save_refund_fields(row, {"community": value.strip()})
    return back(f"/refunds/{row}", "Saved community." if written else "No change.", True)


@app.post("/refunds/{row}/trigger")
def refund_trigger(request: Request, row: int, value: str = Form(""), back_to: str = Form("/refunds"),
                   u: User = Depends(require_editor)):
    msg, ok = _apply_refund_trigger(gclient(u), u, row, value.strip())
    return back(back_to if back_to.startswith("/") else "/refunds", msg, ok)


@app.get("/refunds/new", response_class=HTMLResponse)
def refund_new_form(request: Request, u: User = Depends(require_superuser)):
    return render(request, "refund_new.html")


@app.post("/refunds/new")
def refund_new(name: str = Form(""), email: str = Form(""), phone: str = Form(""),
               group: str = Form(""), reason: str = Form(""), funnel: str = Form(""),
               funnel_final: str = Form(""), community: str = Form(""), amount: str = Form(""),
               u: User = Depends(require_superuser)):
    row = create_test_refund({"name": name, "email": email, "phone": phone, "group": group,
                              "reason": reason, "funnel": funnel, "funnel_final": funnel_final,
                              "community": community, "amount": amount})
    return RedirectResponse(f"/refunds/{row}?msg={quote('Test entry added.')}&ok=1", status_code=303)


@app.get("/duplicates", response_class=HTMLResponse)
def duplicates_list(request: Request, u: User = Depends(require_user)):
    """Refund entries marked Duplicate (22 Oct 2026) -- stored in their own
    table, completely separate from refunds."""
    q = request.query_params.get("q", "").strip().lower()
    rows = load_duplicates()
    if q:
        rows = [r for r in rows if q in (r.name + " " + r.email + " " + r.community + " " + r.phone).lower()]
    rows.reverse()
    return render(request, "duplicates.html", q=q, **paginate(request, rows))


@app.post("/duplicates/{dup_id}/restore")
def duplicate_restore(dup_id: int, u: User = Depends(require_editor)):
    d = next((r for r in load_duplicates() if r.row == dup_id), None)
    new_id = restore_duplicate(dup_id) if d else None
    if new_id is None:
        return back("/duplicates", f"Entry {dup_id} is no longer in the Duplicate tab.", False)
    log_action(u, "refund_duplicate_restore", f"duplicate {dup_id} -> refund row {new_id}",
               f"{d.name} <{d.email}> {d.community} {d.amount}")
    return back("/duplicates", f"{d.name} restored to the Refunds tab as row {new_id}.", True)


@app.get("/refunds/{row}", response_class=HTMLResponse)
def refund_detail(request: Request, row: int, u: User = Depends(require_user)):
    r = load_refund(row)
    if not r:
        raise HTTPException(404, f"Row {row} is empty")
    d = refunds.handoff_data(r, u.display, u.email)
    tracker_lookup = None
    if u.is_superuser and tracker_app.configured():
        try:
            tracker_lookup = tracker_app.find(r.key)
        except tracker_app.TrackerError as e:
            tracker_lookup = {"error": str(e)}
    return render(request, "refund_detail.html", r=r,
                  headers=REFUND_HEADERS,
                  trigger_options=REFUND_TRIGGER_OPTIONS,
                  blockers=r.blockers(),
                  learner_subject=refunds.learner_subject(r),
                  learner_html=refunds.learner_email_html(r),
                  team_html=refunds.team_email_html(d, "(doc link)"),
                  recipients=refunds.recipients(),
                  reply_to=d.approved_by_email,
                  tracker_lookup=tracker_lookup)


@app.post("/refunds/{row}/approve")
def refund_approve(row: int, u: User = Depends(require_editor)):
    g = gclient(u)
    first, second = refunds.approve(g, row, u.display, u.email)
    msg = ("Learner: " + first.message) + (f" · Team: {second.message}" if second else "")
    return back(f"/refunds/{row}", msg, first.ok and (second is None or second.ok))


@app.post("/refunds/{row}/handoff")
def refund_handoff(row: int, u: User = Depends(require_editor)):
    g = gclient(u)
    r = load_refund(row)
    if not r:
        raise HTTPException(404)
    if not r.sent:
        return back(f"/refunds/{row}", "The learner has not been emailed yet — approve first.", False)
    out = refunds.handoff_and_record(g, r, u.display, u.email)
    return back(f"/refunds/{row}", "Team: " + out.message, out.ok)


@app.post("/refunds/{row}/handoff-force")
def refund_handoff_force(row: int, u: User = Depends(require_superuser)):
    """Force-resend the finance email even if the tracker app (or sheet)
    already has it marked Sent — deliberately bypasses the never-twice
    guard, for retesting a row (or fixing a genuinely wrong send) rather
    than the normal Retry, which only fills what's missing. Superuser only:
    a real row's finance team could get a duplicate email if misused."""
    g = gclient(u)
    r = load_refund(row)
    if not r:
        raise HTTPException(404)
    if not r.sent:
        return back(f"/refunds/{row}", "The learner has not been emailed yet — approve first.", False)
    out = refunds.handoff_and_record(g, r, u.display, u.email, force=True)
    log_action(u, "refund_handoff_force", f"row {row}", f"{r.name} <{r.email}> — {out.message}")
    return back(f"/refunds/{row}", "Team (forced): " + out.message, out.ok)


@app.post("/refunds/{row}/resend")
def refund_resend(row: int, u: User = Depends(require_editor)):
    out = refunds.resend_learner_email(row, u.display)
    return back(f"/refunds/{row}", "Learner: " + out.message, out.ok)


@app.post("/refunds/{row}/delete")
def refund_delete(row: int, u: User = Depends(require_superuser)):
    r = load_refund(row)
    ok = delete_refund(row)
    if ok and r:
        log_action(u, "refund_delete", f"row {row}", f"{r.name} <{r.email}> {r.community} {r.amount}")
    return back("/refunds", f"Row {row} deleted." if ok else f"Row {row} was already gone.", ok)


# ---------------------------------------------------------------------------
# Ticket replies
# ---------------------------------------------------------------------------

ALL_VALUES = "__all__"
DEFAULT_TICKET_OWNERS = ["Community Team"]
TRIGGER_EXCLUDE_DEFAULT = "NA"


def _filtered_tickets(request: Request) -> dict:
    """Same view/search/owner/status/trigger filtering replies_list applies,
    factored out so the CSV export ("download all filtered") sees exactly
    the rows the list page would show, not the unfiltered table.

    Owner defaults to "Community Team" only (21 Sep 2026: a lot of rows sit
    with an individual agent's name, or "Unassigned (...)", once claimed —
    those aren't what the team works from day to day); Zoho status defaults
    to everything; Trigger defaults to everything EXCEPT "NA" (24 Sep 2026).
    Each default only applies when its query param is missing from the URL
    entirely — the corresponding "All ..." checkbox is how a click asks for
    every value of that filter instead (?owner=__all__ etc.)."""
    view = request.query_params.get("view", "pending")
    q = request.query_params.get("q", "").strip().lower()

    with get_conn() as c:
        all_owners = c.execute(
            "SELECT owner AS value, COUNT(*) AS n FROM tickets WHERE owner != '' "
            "GROUP BY owner ORDER BY n DESC").fetchall()
        all_statuses = c.execute(
            "SELECT zoho_status AS value, COUNT(*) AS n FROM tickets WHERE zoho_status != '' "
            "GROUP BY zoho_status ORDER BY n DESC").fetchall()
        all_triggers = c.execute(
            "SELECT trigger_value AS value, COUNT(*) AS n FROM tickets "
            "GROUP BY trigger_value ORDER BY n DESC").fetchall()

    owners = request.query_params.getlist("owner") or list(DEFAULT_TICKET_OWNERS)
    statuses = request.query_params.getlist("status") or [ALL_VALUES]
    triggers = request.query_params.getlist("trigger") or [
        r["value"] for r in all_triggers if r["value"] != TRIGGER_EXCLUDE_DEFAULT]

    rows = load_tickets()
    if view == "pending":
        rows = [t for t in rows if t.pending]
    elif view == "unsent":
        rows = [t for t in rows if not t.sent]
    elif view == "sent":
        rows = [t for t in rows if t.sent]
    if ALL_VALUES not in owners:
        owner_set = set(owners)
        rows = [t for t in rows if t.owner in owner_set]
    if ALL_VALUES not in statuses:
        status_set = set(statuses)
        rows = [t for t in rows if t.zoho_status in status_set]
    if ALL_VALUES not in triggers:
        trigger_set = set(triggers)
        rows = [t for t in rows if t.trigger in trigger_set]
    ef = _ticket_extra_filters(request)
    rows = _apply_ticket_extra_filters(rows, ef)
    if q:
        rows = [t for t in rows if q in (t.ticket + " " + t.name + " " + t.email + " " + t.course + " " + t.requirement).lower()]
    rows.reverse()
    return {"rows": rows, "view": view, "q": q, "ef": ef,
           "owners": owners, "all_owners": all_owners,
           "statuses": statuses, "all_statuses": all_statuses,
           "triggers": triggers, "all_triggers": all_triggers}



# Extra Ticket-replies filters (4 Dec 2026), added to the Owner / Zoho status /
# Trigger ones inside the same Filters panel as on Refunds: text boxes for
# ticket no. / name / email / phone, a Ticket date from-to range, and
# tick-lists for Course and Category (nothing ticked = no restriction).
TICKET_TEXT_FILTERS = [("f_ticket", "Ticket no.", "ticket"), ("f_name", "Learner name", "name"),
                       ("f_email", "Email", "email"), ("f_phone", "Phone / contact number", "phone")]
TICKET_MULTI_FILTERS = [("fcourse", "Course"), ("fcat", "Category")]


def _ticket_extra_filters(request: Request) -> dict:
    qp = request.query_params
    f = {key: qp.get(key, "").strip() for key, _l, _a in TICKET_TEXT_FILTERS}
    f["dfrom"] = qp.get("dfrom", "").strip()
    f["dto"] = qp.get("dto", "").strip()
    for key, _label in TICKET_MULTI_FILTERS:
        f[key] = list(qp.getlist(key))
    return f


def _ticket_extra_pairs(f: dict) -> list[tuple[str, str]]:
    """(name, value) for every extra filter that is filled in -- the single
    source for both the page-link query string and the search box's hidden
    inputs."""
    pairs = [(k, f[k]) for k, _l, _a in TICKET_TEXT_FILTERS if f[k]]
    pairs += [(k, f[k]) for k in ("dfrom", "dto") if f[k]]
    for k, _label in TICKET_MULTI_FILTERS:
        pairs += [(k, v) for v in f[k]]
    return pairs


def _ticket_day(t):
    """Ticket date as a date, from the "dd/mm/yyyy hh:mm:ss" display text."""
    try:
        return datetime.strptime(t.created.strip()[:10], "%d/%m/%Y").date()
    except ValueError:
        return None


def _ticket_field(t, key: str) -> str:
    return {"fcourse": t.course, "fcat": t.category}[key]


def _apply_ticket_extra_filters(rows: list, f: dict) -> list:
    for key, _label, attr in TICKET_TEXT_FILTERS:
        needle = f[key].lower().lstrip("#")
        if needle:
            rows = [t for t in rows if needle in str(getattr(t, attr)).lower()]
    bounds = []
    for key in ("dfrom", "dto"):
        try:
            bounds.append(date.fromisoformat(f[key]) if f[key] else None)
        except ValueError:
            bounds.append(None)
    lo, hi = bounds
    if lo or hi:
        rows = [t for t in rows if (d := _ticket_day(t)) and (not lo or d >= lo) and (not hi or d <= hi)]
    for key, _label in TICKET_MULTI_FILTERS:
        if f[key]:
            wanted = {("" if v == BLANK_VALUE else v) for v in f[key]}
            rows = [t for t in rows if _ticket_field(t, key) in wanted]
    return rows


def _ticket_filter_options() -> dict:
    all_rows = load_tickets()
    out = {}
    for key, _label in TICKET_MULTI_FILTERS:
        counts: dict[str, int] = {}
        for t in all_rows:
            v = _ticket_field(t, key)
            counts[v] = counts.get(v, 0) + 1
        out[key] = [{"value": (v or BLANK_VALUE), "label": (v or "(blank)"), "n": n}
                    for v, n in sorted(counts.items(), key=lambda kv: (kv[0] == "", kv[0].lower()))]
    return out


def _filters_qs(owners: list[str], statuses: list[str], triggers: list[str], extra: list | None = None) -> str:
    parts = [f"&owner={quote(o)}" for o in owners]
    parts += [f"&status={quote(s)}" for s in statuses]
    parts += [f"&trigger={quote(t)}" for t in triggers]
    parts += [f"&{k}={quote(v)}" for k, v in (extra or [])]
    return "".join(parts)


def _filter_summary(selected: list[str], all_values: list[str], all_label: str) -> str:
    """Short label for a filter's collapsed toggle button — 'All owners',
    'Community Team', 'All except NA', or 'N selected'."""
    if ALL_VALUES in selected:
        return all_label
    if not selected:
        return "none"
    selected_set = set(selected)
    missing = [v for v in all_values if v not in selected_set]
    if not missing:
        return all_label
    if len(missing) == 1 and len(selected_set) > 1:
        return f"All except {missing[0] or '(blank)'}"
    labeled = [s or "(blank)" for s in selected]
    return ", ".join(labeled) if len(labeled) <= 2 else f"{len(labeled)} selected"


@app.get("/replies", response_class=HTMLResponse)
def replies_list(request: Request, u: User = Depends(require_user)):
    ft = _filtered_tickets(request)
    pairs = _ticket_extra_pairs(ft["ef"])
    filters_qs = _filters_qs(ft["owners"], ft["statuses"], ft["triggers"], pairs)
    return render(request, "replies.html", view=ft["view"], q=ft["q"],
                  ef=ft["ef"], extra_pairs=pairs, extra_active=len(pairs) and (
                      sum(1 for k, _l, _a in TICKET_TEXT_FILTERS if ft["ef"][k])
                      + (1 if (ft["ef"]["dfrom"] or ft["ef"]["dto"]) else 0)
                      + sum(1 for k, _l in TICKET_MULTI_FILTERS if ft["ef"][k])),
                  text_filters=TICKET_TEXT_FILTERS, multi_filters=TICKET_MULTI_FILTERS,
                  filter_options=_ticket_filter_options(), blank_value=BLANK_VALUE,
                  owners=ft["owners"], all_owners=ft["all_owners"],
                  owner_summary=_filter_summary(ft["owners"], [r["value"] for r in ft["all_owners"]], "All owners"),
                  statuses=ft["statuses"], all_statuses=ft["all_statuses"],
                  status_summary=_filter_summary(ft["statuses"], [r["value"] for r in ft["all_statuses"]], "All statuses"),
                  triggers=ft["triggers"], all_triggers=ft["all_triggers"],
                  trigger_summary=_filter_summary(ft["triggers"], [r["value"] for r in ft["all_triggers"]], "All triggers"),
                  filters_qs=filters_qs, headers=MAIN_HEADERS,
                  trigger_options=TRIGGER_FALLBACK, status_options=STATUS_FALLBACK,
                  **paginate(request, ft["rows"]))


@app.get("/replies/export.csv")
def replies_export(request: Request, u: User = Depends(require_editor)):
    """?scope=page exports just the current page (same slice paginate() would
    show); anything else exports every row matching the current view/search/
    owner/status/trigger/extra filters. Superuser only from 24 Sep 2026;
    opened to every editor (the agents) on 4 Dec 2026 -- delete stays
    superuser-only."""
    ft = _filtered_tickets(request)
    rows = ft["rows"]
    if request.query_params.get("scope") == "page":
        rows = paginate(request, rows)["rows"]
    stamp = datetime.now(settings.tz).strftime("%Y%m%d-%H%M")
    log_action(u, "tickets_export", f"view={ft['view']}", f"{len(rows)} row(s)")
    return csv_response(TICKET_CSV_HEADER, [ticket_csv_row(t) for t in rows], f"tickets-{ft['view']}-{stamp}.csv")


@app.post("/replies/export-selected.csv")
def replies_export_selected(ids: list[int] = Form([]), u: User = Depends(require_editor)):
    if not ids:
        return back("/replies", "No rows selected to download.", False)
    id_set = set(ids)
    rows = [t for t in load_tickets() if t.row in id_set]
    stamp = datetime.now(settings.tz).strftime("%Y%m%d-%H%M")
    log_action(u, "tickets_export_selected", f"{len(rows)} row(s)", ", ".join(str(t.row) for t in rows))
    return csv_response(TICKET_CSV_HEADER, [ticket_csv_row(t) for t in rows], f"tickets-selected-{stamp}.csv")


@app.post("/replies/bulk-delete")
def replies_bulk_delete(ids: list[int] = Form([]), u: User = Depends(require_superuser)):
    if not ids:
        return back("/replies", "No rows selected to delete.", False)
    n = 0
    for i in ids:
        t = load_ticket(i)
        if t and delete_ticket(i):
            log_action(u, "ticket_delete", f"row {i}", f"#{t.ticket} {t.name} <{t.email}>")
            n += 1
    return back("/replies", f"Deleted {n} row(s).", True)


@app.post("/replies/bulk-unassign")
def replies_bulk_unassign(ids: list[int] = Form([]), u: User = Depends(require_editor)):
    """Sends each selected ticket back to its department's unassigned pool
    in Zoho (29 Sep 2026, for a ticket that landed on Community Team but
    isn't actually theirs) -- same department, same Zoho status, only the
    assignee changes. The row itself is never deleted here: its Owner is
    just updated to match, so it naturally drops out of the default
    "Ticket owner: Community Team" filter on its own, but stays visible
    (and auditable) under "All owners". Zoho status keeps getting refreshed
    for it same as any other ticket -- nothing special needed for that."""
    if not ids:
        return back("/replies", "No rows selected to unassign.", False)
    unassigned = 0
    failed = 0
    for row_id in ids:
        t = load_ticket(row_id)
        if not t or not t.ticket_id:
            failed += 1
            continue
        try:
            zoho.unassign_ticket(t.ticket_id)
            new_owner = f"Unassigned ({t.brand})" if t.brand else "Unassigned"
            with get_conn() as c:
                c.execute("UPDATE tickets SET owner=? WHERE id=?", (new_owner, row_id))
            log_action(u, "ticket_unassign", f"row {row_id} (#{t.ticket})", f"{t.owner} -> {new_owner}")
            unassigned += 1
        except Exception:  # noqa: BLE001 — one bad ticket must not stop the batch
            failed += 1
    return back("/replies", f"Unassigned {unassigned} ticket(s)." + (f" {failed} failed." if failed else ""),
               failed == 0)


@app.post("/replies/{row}/cell")
def reply_cell(row: int, field: str = Form(...), value: str = Form(""), u: User = Depends(require_editor)):
    """Inline edit from the list: one field (resolution, status, …), saved
    when the agent clicks away. Never sends — Trigger has its own route."""
    if field not in MAIN_EDITABLE or field == "trigger":
        return JSONResponse({"ok": False, "msg": "not editable"}, status_code=400)
    written = save_main_fields(row, {field: value.strip()})
    return JSONResponse({"ok": True, "msg": ("saved " + ", ".join(written)) if written else "no change"})


def _apply_reply_trigger(u: User, row: int, value: str) -> tuple[str, bool]:
    """The trigger field set from the app. "Yes" on an unsent row SENDS."""
    t = load_ticket(row)
    if not t:
        return f"Row {row} is empty", False
    if value.lower() == "yes" and not t.sent:
        out = replies.send(row, u.display)
        return out.message, out.ok
    if value != t.trigger:
        save_main_fields(row, {"trigger": value})
        return f'Row {row}: Trigger set to "{value or "(blank)"}"' + (" — already sent, nothing re-sent." if t.sent else "."), True
    return f"Row {row}: no change.", True


@app.post("/replies/{row}/trigger")
def reply_trigger(request: Request, row: int, value: str = Form(""), back_to: str = Form("/replies"),
                  u: User = Depends(require_editor)):
    msg, ok = _apply_reply_trigger(u, row, value.strip())
    return back(back_to if back_to.startswith("/") else "/replies", msg, ok)


@app.get("/replies/new", response_class=HTMLResponse)
def reply_new_form(request: Request, u: User = Depends(require_superuser)):
    return render(request, "reply_new.html")


@app.post("/replies/new")
def reply_new(ticket: str = Form(""), owner: str = Form(""), brand: str = Form(""),
              name: str = Form(""), email: str = Form(""), phone: str = Form(""),
              course: str = Form(""), requirement: str = Form(""),
              u: User = Depends(require_superuser)):
    try:
        row = create_test_ticket({"ticket": ticket, "owner": owner, "brand": brand, "name": name,
                                  "email": email, "phone": phone, "course": course,
                                  "requirement": requirement})
    except sqlite3.IntegrityError:
        return RedirectResponse(f"/replies/new?msg={quote('That ticket number is already in use — leave it blank to auto-generate one.')}&ok=0", status_code=303)
    return RedirectResponse(f"/replies/{row}?msg={quote('Test entry added.')}&ok=1", status_code=303)


@app.get("/replies/{row}", response_class=HTMLResponse)
def reply_detail(request: Request, row: int, u: User = Depends(require_user)):
    t = load_ticket(row)
    if not t:
        raise HTTPException(404, f"Row {row} is empty")
    return render(request, "reply_detail.html", t=t, blockers=replies.blockers(t),
                  preview=replies.reply_html(t), from_address=replies.from_address(t.brand),
                  trigger_options=TRIGGER_FALLBACK, status_options=STATUS_FALLBACK)


@app.post("/replies/{row}/save")
def reply_save(row: int, course: str = Form(""), requirement: str = Form(""), resolution: str = Form(""),
               res_status: str = Form(""), trigger: str = Form(""),
               u: User = Depends(require_editor)):
    """Saves every editable field, then — if Trigger is "Yes" and the row is
    unsent — sends, exactly as choosing Yes on the list would."""
    fields = {"course": course.strip(), "requirement": requirement.strip(),
              "resolution": resolution.strip(), "res_status": res_status.strip()}
    written = save_main_fields(row, fields)
    msg, ok = _apply_reply_trigger(u, row, trigger.strip())
    if written:
        msg = f"Saved {', '.join(written)}. " + msg
    return back(f"/replies/{row}", msg, ok)


@app.post("/replies/{row}/send")
def reply_send(row: int, resend: str = Form(""), u: User = Depends(require_editor)):
    forced = resend == "1"
    out = replies.send(row, u.display, allow_resend=forced)
    if forced:
        t = load_ticket(row)
        log_action(u, "ticket_resend_force", f"row {row}" + (f" (#{t.ticket})" if t else ""), out.message)
    return back(f"/replies/{row}", out.message, out.ok)


@app.post("/replies/{row}/delete")
def reply_delete(row: int, u: User = Depends(require_superuser)):
    t = load_ticket(row)
    ok = delete_ticket(row)
    if ok and t:
        log_action(u, "ticket_delete", f"row {row}", f"#{t.ticket} {t.name} <{t.email}>")
    return back("/replies", f"Row {row} deleted." if ok else f"Row {row} was already gone.", ok)


@app.get("/tickets/{number}", response_class=HTMLResponse)
def ticket_thread(request: Request, number: str, u: User = Depends(require_user)):
    ticket_id = replies.resolve_ticket_id(number)
    if not ticket_id:
        return render(request, "error.html", error=f"Ticket #{number} not found in Zoho Desk")
    try:
        t = zoho.ticket(ticket_id) or {}
        convs = zoho.conversations(ticket_id)
        dept = zoho.department_map().get(str(t.get("departmentId", "")), "")
    except zoho.ZohoError as e:
        return render(request, "error.html", error=str(e))
    blocks = []
    if t.get("description"):
        blocks.append({"cls": "desc", "who": "Original request", "when": t.get("createdTime", ""),
                       "text": zoho.html_to_text(t["description"]), "attachments": [], "tag": ""})
    for c in convs:
        if c["type"] == "email":
            internal = is_internal(c["from_email"]) or is_internal(c["author_email"])
            if c["is_draft"]:
                cls, who, tag = "drf", f"{c['author'] or 'Support'} (support)", "DRAFT — NEVER SENT"
            elif c["direction"] == "out" or internal:
                cls, who, tag = "out", f"{c['author'] or 'Support'} (support)", ""
            else:
                cls, who, tag = "in", f"{c['author'] or c['from_email'] or 'Learner'} (learner)", ""
        else:
            cls = "prv" if c["direction"] == "private" else "cmt"
            who = (c["author"] or "Agent") + (" (internal note)" if cls == "prv" else " (comment)")
            tag = ""
        blocks.append({"cls": cls, "who": who, "when": c["time"], "text": c["text"],
                       "attachments": c["attachments"], "links": c.get("attachment_links", []), "tag": tag})
    blocks.reverse()
    contact = t.get("contact") or {}
    return render(request, "ticket.html", number=number, t=t, dept=dept, blocks=blocks,
                  contact=f"{contact.get('firstName', '')} {contact.get('lastName', '')}".strip())


# Types a browser may show inline. Anything else (HTML, SVG, scripts, Office
# files... a learner can attach anything) is forced to download instead, so a
# hostile file can never run in this app's own origin.
_INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf"}


@app.get("/tickets/{number}/attachment/{kind}/{parent_id}/{attachment_id}")
def ticket_attachment(number: str, kind: str, parent_id: str, attachment_id: str,
                      u: User = Depends(require_user)):
    """A learner's attachment, fetched with the app's own Zoho login (the
    ticket page's links can't open Zoho's download URL directly -- it needs a
    token the browser doesn't have). The path is built here from validated
    pieces, never taken from the request, so this can only ever read an
    attachment of the ticket named in the URL."""
    if kind not in ("threads", "comments") or not (parent_id.isdigit() and attachment_id.isdigit()):
        raise HTTPException(404)
    ticket_id = replies.resolve_ticket_id(number)
    if not ticket_id:
        raise HTTPException(404, f"Ticket #{number} not found in Zoho Desk")
    try:
        r = zoho.attachment_content(ticket_id, kind, parent_id, attachment_id)
    except zoho.ZohoError as e:
        raise HTTPException(502, str(e))
    if r.status_code != 200:
        raise HTTPException(404, f"Zoho could not return that attachment (HTTP {r.status_code}).")
    ctype = (r.headers.get("content-type") or "application/octet-stream").split(";")[0].strip().lower()
    inline = ctype in _INLINE_TYPES
    disposition = r.headers.get("content-disposition", "")
    if not inline:
        ctype = "application/octet-stream"
        disposition = disposition.replace("inline", "attachment") or "attachment"
    elif not disposition.lower().startswith("inline"):
        disposition = "inline" + disposition[disposition.find(";"):] if ";" in disposition else "inline"
    return Response(r.content, media_type=ctype, headers={
        "Content-Disposition": disposition, "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=3600"})


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

@app.post("/admin/migrate")
def admin_migrate(u: User = Depends(require_editor)):
    """One-off: copy every row still only in the two sheets into the app's
    own database. Safe to run more than once — already-migrated rows are
    skipped, not duplicated (see migrate.py)."""
    g = gclient(u)
    report = migrate.run_migration(g)
    msg = (f"Tickets: {report.tickets_migrated} migrated, {report.tickets_skipped} already there"
          f"{f', {len(report.tickets_failed)} FAILED' if report.tickets_failed else ''}. "
          f"Refunds: {report.refunds_migrated} migrated, {report.refunds_skipped} already there"
          f"{f', {len(report.refunds_failed)} FAILED' if report.refunds_failed else ''}.")
    if report.tickets_failed or report.refunds_failed:
        msg += " Failures: " + "; ".join(report.tickets_failed + report.refunds_failed)[:500]
    return back("/diagnostics", msg, not (report.tickets_failed or report.refunds_failed))


@app.post("/admin/resync-replies")
def admin_resync_replies(u: User = Depends(require_editor)):
    """Pull the sheet's CURRENT reply-workflow columns (course, requirement,
    resolution, res_status, trigger, sent_at, sent_by, category, result)
    into the database for tickets already there — for when the sheet, not
    the app, was used to reply/send. See migrate.resync_ticket_replies."""
    g = gclient(u)
    report = migrate.resync_ticket_replies(g)
    msg = f"{report.updated} ticket(s) updated, {report.unchanged} already matched, {report.inserted} new"
    if report.failed:
        msg += f", {len(report.failed)} FAILED: " + "; ".join(report.failed)[:500]
    return back("/diagnostics", msg, not report.failed)


# ---------------------------------------------------------------------------
# Sync pipeline — manual triggers, for testing without waiting on the
# schedule.
# ---------------------------------------------------------------------------

@app.post("/admin/sync/tickets")
def admin_sync_tickets(back_to: str = Form("/diagnostics"), u: User = Depends(require_editor)):
    """Incremental sync + reassignment sweep in one click (28 Sep 2026) --
    see zoho_sync.run_full_sync()."""
    result = zoho_sync.run_full_sync()
    return back(back_to if back_to.startswith("/") else "/diagnostics", f"Ticket sync: {result}",
               "failed" not in result or not result.get("failed"))


@app.post("/admin/sync/tickets/reassigned")
def admin_sync_tickets_reassigned(u: User = Depends(require_editor)):
    result = zoho_sync.run_reassignment_sweep()
    return back("/diagnostics", f"Reassignment sweep: {result}", not result.get("failed"))


@app.post("/admin/sync/tickets/backfill-extraction")
def admin_backfill_extraction(u: User = Depends(require_editor)):
    """Also runs automatically at the end of every sync, capped the same way
    (see _process_batch / EXTRACTION_BACKFILL_MAX_PER_SYNC); this button is
    just for checking the result right now instead of waiting for the next
    scheduled sync."""
    result = zoho_sync.backfill_extraction(settings.extraction_backfill_max_per_sync)
    return back("/diagnostics", f"Extraction backfill: {result}", not result.get("still_pending"))


@app.post("/admin/sync/statuses")
def admin_sync_statuses(u: User = Depends(require_editor)):
    result = zoho_sync.refresh_statuses()
    return back("/diagnostics", f"Status refresh: {result}", True)


@app.post("/admin/sync/statuses/full-audit")
def admin_full_status_audit(u: User = Depends(require_editor)):
    result = zoho_sync.full_status_audit()
    return back("/diagnostics", f"Full status audit: {result}", True)


@app.post("/admin/sync/refunds")
def admin_sync_refunds(u: User = Depends(require_editor)):
    result = refund_intake.run()
    return back("/diagnostics", f"Refund intake: {result}", True)


@app.post("/refunds/refresh-duplicates")
def refunds_refresh_duplicates(u: User = Depends(require_editor)):
    """Fills / re-checks the Original / Duplicate label (column L) on every
    refund in the app from the sheet's column O."""
    try:
        result = refund_intake.refresh_dup_now()
    except Exception as e:  # noqa: BLE001 -- a sheet read failure should be shown, not a 500
        return back("/refunds?view=all", f"Original / Duplicate refresh failed: {e}", False)
    log_action(u, "refunds_refresh_duplicates", "all refunds", str(result))
    return back("/refunds?view=all", f"Original / Duplicate refreshed: {result}", True)


@app.post("/admin/sync/refunds/test-source")
def admin_test_refund_source(u: User = Depends(require_editor)):
    """Read-only check of the refund source sheet (Zoho or Google)."""
    try:
        if settings.rf_use_zoho:
            from . import zoho_sheet
            res = zoho_sheet.probe(settings.rf_zoho_sheet_id, settings.rf_source_tab)
            return back("/diagnostics", f"Zoho Sheet OK: {res}", True)
        rows = refund_intake._read_sheet()
        return back("/diagnostics", f"Google Sheet OK: {len(rows)} rows read", True)
    except Exception as e:  # noqa: BLE001
        return back("/diagnostics", f"Refund sheet test failed: {e}", False)


@app.post("/admin/refunds/mark-august-handled")
def admin_mark_august_handled(u: User = Depends(require_editor)):
    """One-off (7 Dec 2026): the 18 August entries imported late were already
    handled by hand. Sets Trigger = Yes, Sent = "Previous entries", Reply
    status = "Email sent" on every UNSENT refund submitted before 1 Sep 2026
    with no trigger yet, so they show as already-sent. Writes straight to the
    database -- no email, no handoff, no Zoho call. Idempotent."""
    cutoff = datetime(2026, 9, 1, tzinfo=settings.tz).isoformat()
    with get_conn() as c:
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM refunds WHERE sent_at='' AND trigger_value='' AND timestamp_at < ?", (cutoff,))]
        for i in ids:
            c.execute("UPDATE refunds SET trigger_value='Yes', sent_at='Previous entries', "
                      "result='Email sent' WHERE id=?", (i,))
    log_action(u, "refunds_mark_august_handled", f"{len(ids)} rows", f"rows {ids}")
    return back("/diagnostics", f"Marked {len(ids)} August refund(s) as previously handled (no email sent): rows {ids}", True)


@app.post("/admin/sync/refunds/resync-unsent")
def admin_resync_unsent_refunds(u: User = Depends(require_editor)):
    result = refund_intake.resync_unsent()
    return back("/diagnostics", f"Resync unsent refunds from Refund_Clean: {result}", True)


@app.post("/admin/sync/course-master")
def admin_sync_course_master(u: User = Depends(require_editor)):
    result = course_master.refresh()
    return back("/diagnostics", f"Course master refresh: {result}", True)


@app.post("/admin/sync/errors/clear")
def admin_clear_sync_errors(u: User = Depends(require_superuser)):
    with get_conn() as c:
        n = c.execute("DELETE FROM sync_log WHERE status='ERROR'").rowcount
    log_action(u, "clear_sync_errors", "sync_log", f"{n} row(s) cleared")
    return back("/diagnostics", f"Cleared {n} sync error log row(s).", True)


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Read-only export for the Master Refund Tracker (Hardik, 21 Sep 2026)
# ---------------------------------------------------------------------------
# The tracker shows a read-only "Community Refunds" tab mirroring the Refunds
# page. It cannot sign in with Google, so this one route takes a shared secret
# (EXPORT_API_KEY) in the X-Api-Key header instead. It reads the same rows the
# Refunds page reads and writes nothing. Off (503) until the key is set.

@app.get("/api/refunds.json")
def api_refunds_json(request: Request):
    key = (settings.export_api_key or "").strip()
    if not key:
        raise HTTPException(status_code=503, detail="EXPORT_API_KEY is not set on this app")
    sent = (request.headers.get("x-api-key") or "").strip()
    if not sent or sent != key:
        raise HTTPException(status_code=401, detail="a valid X-Api-Key header is required")
    rows = load_refunds()
    out = []
    for r in rows:
        out.append({
            "row": r.row, "submitted": r.timestamp, "submittedMs": r.timestamp_ms,
            "name": r.name, "email": r.email, "phone": r.phone, "groupForm": r.group,
            "reason": r.reason, "funnel": r.funnel, "funnelFinal": r.funnel_final, "noOrder": r.no_order,
            "community": r.community, "amount": r.amount, "brand": r.brand,
            "trigger": r.trigger, "sentAt": r.sent_at, "sentBy": r.sent_by,
            "result": r.result, "handoff": r.handoff, "sent": r.sent,
        })
    return JSONResponse({
        "app": "community-ops", "generatedAt": datetime.now(timezone.utc).isoformat(),
        "headers": [{"letter": a, "label": b} for a, b in REFUND_HEADERS],
        "count": len(out), "rows": out,
    })


@app.get("/diagnostics", response_class=HTMLResponse)
def diagnostics(request: Request, u: User = Depends(require_superuser)):
    g = gclient(u)
    checks = {}
    checks["Signed in as"] = f"{u.email} ({u.display})"
    z = zoho.check()
    checks["Zoho accounts"] = z.get("accounts", "")
    checks["Zoho Desk API"] = z.get("desk", "")
    checks["Ticket tracker / Community Refund"] = f"app database — {len(load_tickets())} tickets, {len(load_refunds())} refunds ({len(load_duplicates())} more on the Duplicate tab)"
    with get_conn() as c:
        course_rows = c.execute("SELECT COUNT(*) AS n FROM course_purchases").fetchone()["n"]
    checks["Course master mirror"] = f"{course_rows} row(s)" + ("" if course_rows else " — run the refresh below")
    checks["Ticket sync cursor"] = get_state(zoho_sync.LAST_SYNC_KEY) or "(never run)"
    checks["Status sweep cursor"] = get_state(zoho_sync.STATUS_SYNC_KEY) or "(never run)"
    with get_conn() as c:
        extraction_pending_count = c.execute(
            "SELECT COUNT(*) AS n FROM tickets WHERE extraction_pending = 1").fetchone()["n"]
    checks["Extraction backfill pending"] = f"{extraction_pending_count} ticket(s) — name/phone/course still owed from a Gemini outage at insert time"
    checks["Gemini / Revenue configured"] = (
        f"Gemini (extraction fallback + categorisation): {'yes' if settings.gemini_api_key else 'NO — GEMINI_API_KEY not set'}, "
        f"Revenue: {'yes' if settings.revenue_api_url else 'no'}")
    checks["Unattended sync identity"] = settings.sync_service_account_email
    try:
        checks["Team spreadsheet"] = (f'"{g.sheet_title(settings.team_sheet_id)}" — tabs: '
                                      + ", ".join(t["title"] for t in g.sheet_tabs(settings.team_sheet_id)))
    except google.GoogleError as e:
        checks["Team spreadsheet"] = f"CANNOT OPEN — {e}"
    try:
        checks["Doc folder"] = f'"{g.folder_name(settings.team_doc_folder_id)}"'
    except google.GoogleError as e:
        checks["Doc folder"] = f"CANNOT OPEN — {e}"
    rc = refunds.recipients()
    checks["Team email To"] = ", ".join(rc["to"])
    checks["Team email Cc"] = ", ".join(rc["cc"]) or "(none)"
    checks["Team email Bcc"] = ", ".join(rc["bcc"]) or "(none)"
    checks["Team email From"] = f"{u.email} (the signed-in approver)"
    checks["Tracker first auto row"] = str(settings.team_first_auto_row)
    checks["Learner email From"] = settings.rf_from_address
    checks["Reply From (default)"] = settings.reply_default_from
    with get_conn() as c:
        sync_errors = c.execute(
            "SELECT at, ticket, email, ms, error FROM sync_log "
            "WHERE status='ERROR' ORDER BY at DESC LIMIT 20").fetchall()
        activity_log = c.execute(
            "SELECT at, actor, action, target, detail FROM audit_log "
            "ORDER BY at DESC LIMIT 100").fetchall()
    return render(request, "diagnostics.html", checks=checks, missing=settings.missing(),
                  sync_errors=sync_errors, extraction_pending_count=extraction_pending_count,
                  activity_log=activity_log)
