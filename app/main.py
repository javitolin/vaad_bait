import base64
import hashlib
import itertools
import os
from contextvars import ContextVar
from datetime import date, datetime
from typing import Annotated
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import boto3
from fastapi import Depends, FastAPI, Form, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from mangum import Mangum

import auth
import control
import db
import i18n
import ledger
import pdf
from control import RESIDENT, TREASURER, VIEWER
from i18n import _
from ledger import Invalid
from store import Conflict, Store

HERE = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo("Asia/Jerusalem")

# Set only by `make dev`. Refused on Lambda so a stray variable can never switch
# login off in production.
DEV_USER = os.environ.get("DEV_USER", "")
if DEV_USER and os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
    raise RuntimeError("DEV_USER must not be set on Lambda")
DEV_KIND = os.environ.get("DEV_KIND", auth.SUPERADMIN)

BUCKET = os.environ.get("BUCKET")
S3 = boto3.client("s3") if BUCKET else None
DATA_DIR = os.environ.get("DATA_DIR", "/tmp/vaad")
MASTER_PARAM = os.environ.get("MASTER_PARAM", "")
BUILDING_COOKIE = "vaad_building"

_master: bytes | None = None
_control: Store | None = None
_buildings: dict[str, Store] = {}
_current: ContextVar[Store] = ContextVar("building")


def master_key() -> bytes:
    global _master
    if _master is None:
        _master = base64.b64decode(boto3.client("ssm").get_parameter(
            Name=MASTER_PARAM, WithDecryption=True)["Parameter"]["Value"]) if S3 else control.DEV_MASTER
    return _master


def control_store() -> Store:
    global _control
    if _control is None:
        _control = Store(os.path.join(DATA_DIR, "control"), S3, BUCKET, prefix="control/", key=master_key(),
                         db_name="control.sqlite", connect=control.connect)
    return _control


def building_store(tid: str, wrapped: bytes) -> Store:
    if tid not in _buildings:
        _buildings[tid] = Store(os.path.join(DATA_DIR, "t", tid), S3, BUCKET, prefix=f"t/{tid}/",
                                key=control.unwrap(master_key(), tid, wrapped))
    return _buildings[tid]


class CurrentBuilding:
    """The store of the building this request is for. Only the middleware sets it,
    from the session's own memberships, so no route ever picks a building itself."""

    def __getattr__(self, name):
        return getattr(_current.get(), name)


store = CurrentBuilding()

MEMBERS = {VIEWER, RESIDENT}
# Who besides a building's treasurer may open each route, by its function name. A
# route missing here is the treasurer's alone, so a new route starts closed. Routes
# a resident may open check the apartment with own().
ACCESS = {
    "more": MEMBERS, "switch_building": MEMBERS, "set_language": MEMBERS,
    "grid": {VIEWER}, "todo": {VIEWER}, "receipts": {VIEWER}, "print_receipts": {VIEWER}, "receipt": {VIEWER},
    "apartments": {VIEWER}, "accounts": {VIEWER}, "inventory": {VIEWER},
    "receipt_pdf": MEMBERS, "apartment_statement": MEMBERS,
    "expenses_page": MEMBERS, "expense_file": MEMBERS, "summary_pdf": MEMBERS,
    "my_apartment": {RESIDENT}, "save_my_apartment": {RESIDENT},
}
# Open to anyone signed in: home only redirects by role.
PUBLIC = {"login", "callback", "logout", "home"}
# The service owner's pages, for superadmins only, whatever their role in a building.
# A superadmin gets into a building's pages only through a membership there.
ADMIN = {"admin", "create_building"}


class Forbidden(Exception):
    pass


def authorize(request: Request) -> None:
    name = request.scope["route"].name
    role = getattr(request.state, "role", None)
    if name in ADMIN:
        allowed = getattr(request.state, "superadmin", False)
    else:
        allowed = name in PUBLIC or role == TREASURER or role in ACCESS.get(name, ())
    if not allowed:
        raise Forbidden()


def own(request: Request, apt_id: int, missing: str) -> None:
    """A resident reaches only their own apartment; anyone else's answers like one that does not exist."""
    if request.state.apt is not None and apt_id != request.state.apt:
        raise Invalid(missing)


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, dependencies=[Depends(authorize)])
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))


def months() -> tuple[str, ...]:
    return tuple(map(_, ledger.MONTHS_HE))


# Pages show months in the reader's language; PDFs and WhatsApp texts use ledger's Hebrew.
templates.env.filters.update(money=ledger.money, period=lambda p: ledger.period_he(p, months()),
                             periods=lambda p, n=1: ledger.periods_he(p, n, months()),
                             period_add=ledger.period_add, date_he=ledger.date_he,
                             shekels=lambda agorot: f"{round(agorot / 100):,}")
templates.env.globals.update(METHOD_HE=ledger.METHOD_HE, METHOD_SHORT=ledger.METHOD_SHORT, MONTHS_HE=ledger.MONTHS_HE,
                             ROLES_HE=control.ROLES_HE, LANGUAGES=i18n.LANGUAGES, _=_)
# Changes with the files, so a browser never keeps running last deploy's JS or CSS.
templates.env.globals["asset_version"] = hashlib.sha256(b"".join(
    open(os.path.join(HERE, "static", name), "rb").read() for name in ("app.css", "app.js")
)).hexdigest()[:10]


def now() -> datetime:
    return datetime.now(TZ)


def today() -> date:
    return now().date()


def parse_date(text: str, label: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise Invalid(_("{label}: תאריך לא תקין", label=label)) from None


def render(request: Request, name: str, status: int = 200, **context) -> Response:
    state = request.state
    context.update(role=getattr(state, "role", None), building=getattr(state, "building", None),
                   buildings=getattr(state, "buildings", []), superadmin=getattr(state, "superadmin", False))
    context["editor"] = context["role"] == TREASURER
    context["lang"] = i18n.current.get()
    return templates.TemplateResponse(request, name, context, status_code=status)


def see(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def local(path: str, fallback: str) -> str:
    """Only same-site paths, so a crafted form cannot redirect off the app."""
    return path if path.startswith("/") and not path.startswith("//") else fallback


def receipt_text(settings: dict, r: dict) -> str:
    return ledger.fill(settings["wa_receipt"], {
        "name": r["name"], "apt": r["apt_id"], "amount": ledger.money(r["amount"]),
        "period": ledger.periods_he(r["period"], r["months"]), "receipt_no": r["no"],
    })


def refresh() -> None:
    """Creates this month's dues and any recurring expense whose day has come; writes only when needed."""
    through = today().strftime("%Y-%m")
    with store.read() as conn:
        missing = ledger.missing_dues(conn, through) or ledger.missing_recurring(conn, today())
    if missing:
        with store.write() as conn:
            ledger.ensure_dues(conn, through)
            ledger.ensure_recurring(conn, today())


# --- auth ---------------------------------------------------------------------

@app.middleware("http")
async def require_session(request: Request, call_next):
    if request.url.path.startswith(("/auth/", "/static/")):
        return await call_next(request)
    session = (DEV_USER, DEV_KIND) if DEV_USER else auth.session_user(request.cookies.get(auth.SESSION_COOKIE))
    if not session:
        if request.method != "GET":
            # A fetch() cannot follow a redirect to Cognito; app.js sends the page there.
            return Response(status_code=401)
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/auth/login?next=" + quote(target), status_code=302)
    state = request.state
    state.user, kind = session
    state.superadmin = kind == auth.SUPERADMIN
    # Looked up on every request, so removing someone takes effect at once.
    with control_store().read() as conn:
        mine = control.memberships(conn, state.user)
    # The cookie only picks among the user's own buildings; any other value is ignored.
    chosen = next((m for m in mine if m["tid"] == request.cookies.get(BUILDING_COOKIE)), mine[0] if mine else None)
    state.buildings = [(m["tid"], m["name"]) for m in mine]
    state.tid = state.role = state.apt = state.building = None
    if chosen is None:
        if state.superadmin:
            return await call_next(request)  # authorize() lets them reach /admin only
        return render(request, "error.html", 403, heading=_("אין גישה"),
                      message=_("למשתמש {email} אין גישה לאף בניין. אפשר לפנות לגזבר.", email=state.user))
    state.tid, state.role, state.apt, state.building = chosen["tid"], chosen["role"], chosen["apt_id"], chosen["name"]
    token = _current.set(building_store(chosen["tid"], chosen["wrapped_key"]))
    try:
        return await call_next(request)
    finally:
        _current.reset(token)


# Added after require_session, so it runs first and covers its pages and /auth/ too.
@app.middleware("http")
async def language(request: Request, call_next):
    token = i18n.current.set(i18n.pick(request.cookies.get(i18n.COOKIE)))
    try:
        return await call_next(request)
    finally:
        i18n.current.reset(token)


@app.get("/auth/login")
def login(next: str = "/"):
    return RedirectResponse(next if next.startswith("/") else "/", 302) if DEV_USER else auth.login(next)


@app.get("/auth/callback")
def callback(request: Request):
    return auth.callback(dict(request.query_params), request.cookies)


@app.get("/auth/logout")
def logout():
    return RedirectResponse("/", 302) if DEV_USER else auth.logout()


@app.exception_handler(Invalid)
def invalid(request: Request, exc: Invalid):
    return render(request, "error.html", 400, message=str(exc))


@app.exception_handler(RequestValidationError)
def malformed(request: Request, exc: RequestValidationError):
    fields = ", ".join(str(e["loc"][-1]) for e in exc.errors())
    return render(request, "error.html", 400, message=_("שדות חסרים או לא תקינים: {fields}", fields=fields))


@app.exception_handler(Forbidden)
def forbidden(request: Request, _exc: Forbidden):
    return render(request, "error.html", 403, heading=_("אין הרשאה"), message=_("אין לך הרשאה לדף או לפעולה הזאת."))


@app.exception_handler(Conflict)
def conflict(request: Request, _exc: Conflict):
    return render(request, "error.html", 409, message=_("שמירה אחרת התבצעה באותו רגע. רענן את הדף ונסה שוב."))


# --- pages --------------------------------------------------------------------

@app.get("/")
def home(request: Request):
    role = request.state.role
    return RedirectResponse("/admin" if role is None else "/me" if role == RESIDENT else "/grid", 302)


@app.post("/building")
def switch_building(request: Request, tid: Annotated[str, Form()]):
    if tid not in {t for t, _ in request.state.buildings}:
        raise Forbidden()
    response = see("/")
    response.set_cookie(BUILDING_COOKIE, tid, max_age=auth.SESSION_TTL, path="/", secure=True, httponly=True,
                        samesite="lax")
    return response


@app.post("/language")
def set_language(lang: Annotated[str, Form()], back: Annotated[str, Form()] = "/"):
    response = see(local(back, "/"))
    response.set_cookie(i18n.COOKIE, i18n.pick(lang), max_age=365 * 24 * 3600, path="/", secure=True, httponly=True,
                        samesite="lax")
    return response


@app.get("/grid")
def grid(request: Request, year: int | None = None, month: str | None = None):
    refresh()
    current = today().strftime("%Y-%m")
    shown = ledger.check_period(month) if month else current
    year = year or int(shown[:4])
    with store.read() as conn:
        apartments = conn.execute("SELECT * FROM apartments ORDER BY id").fetchall()
        cells = ledger.grid(conn, year, current)
        shown_cells = ledger.grid(conn, int(shown[:4]), current)
        next_month = ledger.period_add(shown, 1)
        next_cells = ledger.grid(conn, int(next_month[:4]), current)
        balances = ledger.balances(conn)
    row = [shown_cells.get((a["id"], shown)) or {} for a in apartments]
    marked = ("paid", "received")
    upcoming = [next_cells.get((a["id"], next_month)) or {} for a in apartments]
    return render(
        request, "grid.html", year=year, apartments=apartments, cells=cells, shown_cells=shown_cells,
        balances=balances, periods=[f"{year}-{m:02d}" for m in range(1, 13)], current=current, shown=shown,
        prev_month=ledger.period_add(shown, -1), next_month=next_month,
        received=sum(1 for c in row if c.get("status") in marked),
        # A future month is not missing anything yet, just not marked.
        missing_apts=[a["id"] for a, c in zip(apartments, row) if c.get("status") not in marked],
        with_receipt=sum(1 for c in row if c.get("status") == "paid"),
        next_ready=sum(1 for c in upcoming if c.get("status") in marked),
        next_missing=[a["id"] for a, c in zip(apartments, upcoming) if c.get("status") not in marked],
        rows=(len(apartments) + 1) // 2,
    )


@app.get("/payments/new")
def new_payment(request: Request, apt: int = 1, period: str = ""):
    with store.read() as conn:
        apartments = conn.execute("SELECT * FROM apartments ORDER BY id").fetchall()
    chosen = next((a for a in apartments if a["id"] == apt), apartments[0])
    return render(request, "payment.html", apartments=apartments, apt=chosen,
                  period=period or today().strftime("%Y-%m"), today=today().isoformat())


@app.post("/payments")
def create_payment(
    apt_id: Annotated[int, Form()],
    period: Annotated[str, Form()],
    amount: Annotated[str, Form()],
    method: Annotated[str, Form()],
    paid_on: Annotated[str, Form()],
    cheque_no: Annotated[str, Form()] = "",
    deposited: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
):
    with store.write() as conn:
        no = ledger.record_payment(
            conn, apt_id=apt_id, period=period, amount=ledger.parse_money(amount), method=method,
            paid_on=parse_date(paid_on, _("תאריך")), now=now(), cheque_no=cheque_no,
            deposited=bool(deposited), note=note,
        )
    return see(f"/receipts/{no}?new=1" if no else "/todo")


@app.get("/todo")
def todo(request: Request):
    refresh()
    day = today().isoformat()
    with store.read() as conn:
        held = ledger.held_payments(conn)
        settings = db.settings(conn)
        issued = [ledger.receipt(conn, r["no"]) for r in ledger.recent_receipts(conn, 50)
                  if r["issued_at"][:10] == day and not r["voided_at"]]
        debts = ledger.arrears(conn)
    sent = [{"r": r, "text": receipt_text(settings, r), "phone": ledger.wa_phone(r["phone"])} for r in issued]
    due = sum(1 for p in held if p["method"] == "cheque" and p["cheque_no"] and p["period"] <= day[:7])
    reminders = [{
        "apartment": d["apartment"], "owed": d["owed"], "phone": ledger.wa_phone(d["apartment"]["phone"]),
        "text": ledger.fill(settings["wa_reminder"], {"name": ledger.apartment_name(d["apartment"]), "apt": d["apartment"]["id"],
                                                       "balance": ledger.money(d["owed"])}),
    } for d in debts]
    return render(request, "todo.html", held=held, due=due, issued=sent, reminders=reminders, year=today().year)


@app.post("/marks")
def mark(
    apt_id: Annotated[int, Form()],
    period: Annotated[str, Form()],
    method: Annotated[str, Form()],
    back: Annotated[str, Form()] = "/grid",
    first: Annotated[str, Form()] = "",
):
    # A two-month payment comes with the first of its two months; otherwise it is the month tapped.
    with store.write() as conn:
        ledger.mark(conn, apt_id, first or period, method, today(), months=2 if first else 1)
    return see(local(back, "/grid"))


@app.post("/payments/{payment_id}/unmark")
def unmark(payment_id: int, back: Annotated[str, Form()] = "/grid"):
    with store.write() as conn:
        ledger.unmark(conn, payment_id)
    return see(local(back, "/grid"))


@app.post("/payments/{payment_id}/cheque")
def cheque_number(payment_id: int, cheque_no: Annotated[str, Form()], back: Annotated[str, Form()] = "/todo"):
    with store.write() as conn:
        ledger.set_cheque_no(conn, payment_id, cheque_no)
    return see(local(back, "/todo"))


@app.post("/payments/{payment_id}/clear")
def clear_payment(payment_id: int, back: Annotated[str, Form()] = "/todo"):
    with store.write() as conn:
        ledger.clear_payment(conn, payment_id, today(), now())
    return see(local(back, "/todo"))


@app.post("/payments/{payment_id}/bounce")
def bounce(payment_id: int, back: Annotated[str, Form()] = "/todo"):
    with store.write() as conn:
        ledger.bounce_cheque(conn, payment_id, now())
    return see(local(back, "/todo"))


@app.post("/deposit-due")
def deposit_due(back: Annotated[str, Form()] = "/todo"):
    with store.write() as conn:
        ledger.deposit_due(conn, today(), now())
    return see(local(back, "/todo"))


@app.get("/receipts")
def receipts(request: Request):
    with store.read() as conn:
        rows = ledger.recent_receipts(conn)
    return render(request, "receipts.html", receipts=rows)


def stored_receipt(r: dict, settings: dict) -> bytes:
    # Rendered on first open, then kept: the stored file is what the resident got.
    body = store.get_file(r["s3_key"])
    if body is None:
        body = pdf.receipt_pdf(r, settings, store.location(r["s3_key"]))
        store.put_file(r["s3_key"], body, "application/pdf")
    return body


# Before /receipts/{no}, which would otherwise take "print" as a receipt number.
@app.get("/receipts/print")
def print_receipts(no: Annotated[list[int], Query()] = []):
    if not no:
        raise Invalid(_("לא נבחרו קבלות"))
    with store.read() as conn:
        chosen = sorted((ledger.receipt(conn, n) for n in set(no)), key=lambda r: (r["apt_id"], r["no"]))
        settings = db.settings(conn)
    voided = [str(r["no"]) for r in chosen if r["voided_at"]]
    if voided:
        raise Invalid(_("קבלה מבוטלת לא מודפסת: {numbers}", numbers=", ".join(voided)))
    for r in chosen:
        stored_receipt(r, settings)
    body = pdf.receipts_sheet_pdf([(r, store.location(r["s3_key"])) for r in chosen], settings)
    return Response(body, media_type="application/pdf", headers={"content-disposition": 'inline; filename="receipts.pdf"'})


@app.get("/receipts/{no}")
def receipt(request: Request, no: int, new: bool = False):
    with store.read() as conn:
        r = ledger.receipt(conn, no)
        settings = db.settings(conn)
    return render(request, "receipt.html", r=r, s=settings, new=new, location=store.location(r["s3_key"]),
                  text=receipt_text(settings, r), phone=ledger.wa_phone(r["phone"]))


@app.get("/receipts/{no}/pdf")
def receipt_pdf(request: Request, no: int):
    with store.read() as conn:
        r = ledger.receipt(conn, no)
        settings = db.settings(conn)
    own(request, r["apt_id"], _("אין קבלה {no}", no=no))
    body = stored_receipt(r, settings)
    return Response(body, media_type="application/pdf",
                    headers={"content-disposition": f'inline; filename="receipt-{no}.pdf"'})


@app.post("/receipts/{no}/void")
def void_receipt(no: int, reason: Annotated[str, Form()]):
    with store.write() as conn:
        ledger.void_receipt(conn, no, reason, now())
    return see(f"/receipts/{no}")


@app.get("/apartments")
def apartments(request: Request, saved: bool = False):
    with store.read() as conn:
        rows = conn.execute("SELECT * FROM apartments ORDER BY id").fetchall()
        opening = ledger.opening_balances(conn)
        settings = db.settings(conn)
    year = today().year
    shares = {a["id"]: ledger.fill(settings["wa_statement"], {"name": ledger.apartment_name(a), "year": year, "apt": a["id"]})
              for a in rows}
    return render(request, "apartments.html", apartments=rows, opening=opening, saved=saved, year=year,
                  shares=shares, phones={a["id"]: ledger.wa_phone(a["phone"]) for a in rows})


@app.post("/apartments")
async def save_apartments(request: Request):
    form = await request.form()
    with store.write() as conn:
        for (apt_id,) in conn.execute("SELECT id FROM apartments ORDER BY id").fetchall():
            field = lambda name: str(form.get(f"{name}_{apt_id}", ""))  # noqa: E731
            ledger.update_apartment(
                conn, apt_id, owner=field("owner"), occupant=field("occupant"), phone=field("phone"),
                monthly_fee=ledger.parse_money(field("monthly_fee")), default_method=field("default_method"),
                opening=ledger.parse_money(field("opening")),
            )
    return see("/apartments?saved=1")


@app.get("/apartments/{apt_id}/statement")
def apartment_statement(request: Request, apt_id: int, year: int | None = None):
    own(request, apt_id, _("אין דירה {apt}", apt=apt_id))
    with store.read() as conn:
        st = ledger.statement(conn, apt_id, year or today().year)
        settings = db.settings(conn)
    body = pdf.statement_pdf(st, settings, today().strftime("%d/%m/%Y"))
    return Response(body, media_type="application/pdf",
                    headers={"content-disposition": f'inline; filename="statement-{apt_id}-{st["year"]}.pdf"'})


# --- expenses -----------------------------------------------------------------

MAX_UPLOAD = 5 * 1024 * 1024


@app.get("/expenses")
def expenses_page(request: Request, year: int | None = None, view: str = "list"):
    refresh()
    year = year or today().year
    view = "months" if view == "months" else "list"
    with store.read() as conn:
        rows = ledger.expenses(conn, year)
        rules = ledger.recurring_rules(conn)
        settings = db.settings(conn)
    categories = [c.strip() for c in settings["expense_categories"].splitlines() if c.strip()]
    # Newest month first, as the rows come; months with no expenses are skipped.
    months = [(period, list(items)) for period, items in itertools.groupby(rows, key=lambda e: e["date"][:7])]
    return render(request, "expenses.html", expenses=rows, months=months, view=view, year=year,
                  categories=categories, rules=rules, total=sum(e["amount"] for e in rows),
                  today=today().isoformat(), period=today().strftime("%Y-%m"))


@app.post("/recurring")
def add_recurring(
    category: Annotated[str, Form()],
    amount: Annotated[str, Form()],
    account: Annotated[str, Form()],
    day: Annotated[int, Form()],
    start_period: Annotated[str, Form()],
    months: Annotated[str, Form()] = "",
    vendor: Annotated[str, Form()] = "",
):
    if months.strip() and not months.strip().isdigit():
        raise Invalid(_("מספר חודשים: מספר שלם, או ריק ללא הגבלה"))
    with store.write() as conn:
        ledger.add_recurring(conn, category=category, vendor=vendor, amount=ledger.parse_money(amount), account=account,
                             day=day, start_period=start_period, months=int(months) if months.strip() else None)
        ledger.ensure_recurring(conn, today())
    return see("/expenses#recurring")


@app.post("/recurring/{rule_id}/stop")
def stop_recurring(rule_id: int):
    with store.write() as conn:
        ledger.stop_recurring(conn, rule_id)
    return see("/expenses#recurring")


async def read_uploads(form) -> list[tuple[str, str, bytes]]:
    """The files chosen in a form's `files` field, as (name, content type, bytes)."""
    files = []
    for upload in form.getlist("files"):
        if not getattr(upload, "filename", ""):
            continue
        data = await upload.read()
        if len(data) > MAX_UPLOAD:
            raise Invalid(_("הקובץ {name} גדול מ-5MB", name=upload.filename))
        files.append((upload.filename, upload.content_type or "", data))
    return files


@app.post("/expenses")
async def add_expense(request: Request):
    form = await request.form()
    files = await read_uploads(form)
    with store.write() as conn:
        expense_id = ledger.add_expense(
            conn, day=parse_date(str(form.get("date", "")), _("תאריך")), vendor=str(form.get("vendor", "")),
            category=str(form.get("category", "")), amount=ledger.parse_money(str(form.get("amount", ""))),
            account=str(form.get("account", "")), note=str(form.get("note", "")),
        )
        # Stored before the row commits: a failed upload leaves no expense pointing at nothing.
        for name, content_type, data in files:
            store.put_file(ledger.attach_file(conn, expense_id, name, content_type), data, content_type)
    return see(f"/expenses?year={str(form.get('date', ''))[:4]}")


@app.get("/expenses/files/{file_id}")
def expense_file(file_id: int):
    with store.read() as conn:
        f = ledger.expense_file(conn, file_id)
    body = store.get_file(f["s3_key"])
    if body is None:
        raise Invalid(_("הקובץ לא נמצא באחסון"))
    return Response(body, media_type=f["content_type"], headers={"content-disposition": "inline"})


@app.post("/expenses/{expense_id}/delete")
def delete_expense(expense_id: int, back: Annotated[str, Form()] = "/expenses"):
    with store.write() as conn:
        ledger.delete_expense(conn, expense_id)
    return see(local(back, "/expenses"))


# --- documents: papers kept for the building, by category and apartment ----------

@app.get("/documents")
def documents_page(request: Request, category: str = "", apt: str = ""):
    # A string: the filter form sends an empty value for "all apartments".
    apt_id = int(apt) if apt.isdecimal() else None
    with store.read() as conn:
        apartments = conn.execute("SELECT id FROM apartments ORDER BY id").fetchall()
        categories = [r[0] for r in conn.execute("SELECT DISTINCT category FROM documents ORDER BY category")]
        rows = ledger.documents(conn, category, apt_id)
        # Whatever the apartment filter says, the strip shows every apartment's state in this category.
        signed = ledger.apartments_with_documents(conn, category) if category else set()
    groups = [(name, list(items)) for name, items in itertools.groupby(rows, key=lambda d: d["category"])]
    return render(request, "documents.html", groups=groups, apartments=apartments, categories=categories,
                  category=category, apt=apt_id, signed=signed)


@app.post("/documents")
async def add_document(request: Request):
    form = await request.form()
    files = await read_uploads(form)
    if len(files) != 1:
        raise Invalid(_("צריך לבחור קובץ אחד"))
    (name, content_type, data), = files
    apt = str(form.get("apt_id", ""))
    category = str(form.get("category", ""))
    with store.write() as conn:
        key = ledger.add_document(
            conn, title=str(form.get("title", "")), category=category, apt_id=int(apt) if apt.isdecimal() else None,
            name=name, content_type=content_type, day=today(), note=str(form.get("note", "")))
        # Stored before the row commits, as with an expense's files.
        store.put_file(key, data, content_type)
    return see("/documents?" + urlencode({"category": category.strip()}))


@app.get("/documents/{document_id}/file")
def document_file(document_id: int):
    with store.read() as conn:
        d = ledger.document(conn, document_id)
    body = store.get_file(d["s3_key"])
    if body is None:
        raise Invalid(_("הקובץ לא נמצא באחסון"))
    return Response(body, media_type=d["content_type"], headers={
        "content-disposition": f"inline; filename*=UTF-8''{quote(d['name'] or d['title'])}"})


@app.post("/documents/{document_id}/delete")
def delete_document(document_id: int, back: Annotated[str, Form()] = "/documents"):
    with store.write() as conn:
        ledger.delete_document(conn, document_id)
    return see(local(back, "/documents"))


# --- the two accounts and the yearly summary ----------------------------------

@app.get("/accounts")
def accounts(request: Request, saved: bool = False):
    refresh()
    with store.read() as conn:
        balances = ledger.account_balances(conn)
        recon = ledger.reconciliation(conn)
        transfers = conn.execute("SELECT * FROM transfers ORDER BY date DESC, id DESC LIMIT 20").fetchall()
        incomes = conn.execute("SELECT * FROM incomes ORDER BY date DESC, id DESC LIMIT 20").fetchall()
        statements = conn.execute("SELECT * FROM bank_statements ORDER BY date DESC LIMIT 6").fetchall()
        settings = db.settings(conn)
        years = [r[0] for r in conn.execute(
            "SELECT DISTINCT substr(period, 1, 4) FROM payments UNION SELECT DISTINCT substr(date, 1, 4) FROM expenses "
            "ORDER BY 1 DESC")]
    year = today().year
    return render(request, "accounts.html", balances=balances, recon=recon, transfers=transfers, incomes=incomes,
                  statements=statements,
                  s=settings, saved=saved, today=today().isoformat(), years=years or [str(year)],
                  summary_text={y: ledger.fill(settings["wa_summary"], {"year": y}) for y in (years or [str(year)])})


@app.post("/accounts/openings")
def save_openings(
    accounts_start: Annotated[str, Form()],
    opening_bank: Annotated[str, Form()],
    opening_treasurer: Annotated[str, Form()],
):
    with store.write() as conn:
        db.save_settings(conn, {
            "accounts_start": parse_date(accounts_start, _("תאריך פתיחה")).isoformat(),
            "opening_bank": str(ledger.parse_money(opening_bank)),
            "opening_treasurer": str(ledger.parse_money(opening_treasurer)),
        })
    return see("/accounts?saved=1")


@app.post("/accounts/statement")
def bank_statement(day: Annotated[str, Form()], balance: Annotated[str, Form()]):
    with store.write() as conn:
        ledger.record_bank_statement(conn, parse_date(day, _("תאריך")), ledger.parse_money(balance))
    return see("/accounts")


@app.post("/transfers")
def add_transfer(
    day: Annotated[str, Form()],
    from_account: Annotated[str, Form()],
    amount: Annotated[str, Form()],
    cheque_no: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
):
    with store.write() as conn:
        ledger.add_transfer(conn, day=parse_date(day, _("תאריך")), from_account=from_account,
                            amount=ledger.parse_money(amount), cheque_no=cheque_no, note=note)
    return see("/accounts")


@app.post("/incomes")
def add_income(
    day: Annotated[str, Form()],
    description: Annotated[str, Form()],
    amount: Annotated[str, Form()],
    account: Annotated[str, Form()],
    note: Annotated[str, Form()] = "",
):
    with store.write() as conn:
        ledger.add_income(conn, day=parse_date(day, _("תאריך")), description=description,
                          amount=ledger.parse_money(amount), account=account, note=note)
    return see("/accounts#incomes")


@app.post("/incomes/{income_id}/delete")
def delete_income(income_id: int):
    with store.write() as conn:
        conn.execute("DELETE FROM incomes WHERE id = ?", (income_id,))
    return see("/accounts#incomes")


@app.post("/transfers/{transfer_id}/delete")
def delete_transfer(transfer_id: int):
    with store.write() as conn:
        conn.execute("DELETE FROM transfers WHERE id = ?", (transfer_id,))
    return see("/accounts")


# --- inventory: what the building owns, where it is, who has it -------------------

@app.get("/inventory")
def inventory(request: Request):
    with store.read() as conn:
        items = conn.execute(
            "SELECT i.*, COALESCE((SELECT SUM(qty) FROM loans WHERE item_id = i.id AND returned_on IS NULL), 0) AS out "
            "FROM items i ORDER BY i.name").fetchall()
        out: dict[int, list] = {}
        for loan in conn.execute("SELECT * FROM loans WHERE returned_on IS NULL ORDER BY lent_on, id"):
            out.setdefault(loan["item_id"], []).append(loan)
        back = conn.execute("SELECT loans.*, items.name FROM loans JOIN items ON items.id = item_id "
                            "WHERE returned_on IS NOT NULL ORDER BY returned_on DESC, loans.id DESC LIMIT 50").fetchall()
        holders = [r[0] for r in conn.execute("SELECT DISTINCT holder FROM loans ORDER BY holder")]
    return render(request, "inventory.html", items=items, out=out, back=back, holders=holders, today=today().isoformat())


@app.post("/inventory/items")
def add_item(
    name: Annotated[str, Form()],
    qty: Annotated[int, Form()],
    kept_at: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
):
    with store.write() as conn:
        ledger.add_item(conn, name=name, qty=qty, kept_at=kept_at, note=note)
    return see("/inventory")


@app.post("/inventory/items/{item_id}")
def edit_item(
    item_id: int,
    name: Annotated[str, Form()],
    qty: Annotated[int, Form()],
    kept_at: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
):
    with store.write() as conn:
        ledger.update_item(conn, item_id, name=name, qty=qty, kept_at=kept_at, note=note)
    return see("/inventory")


@app.post("/inventory/items/{item_id}/delete")
def delete_item(item_id: int):
    with store.write() as conn:
        conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
    return see("/inventory")


@app.post("/inventory/items/{item_id}/lend")
def lend_item(
    item_id: int,
    holder: Annotated[str, Form()],
    qty: Annotated[int, Form()],
    day: Annotated[str, Form()],
    note: Annotated[str, Form()] = "",
):
    with store.write() as conn:
        ledger.lend(conn, item_id, holder=holder, qty=qty, day=parse_date(day, _("תאריך מסירה")), note=note)
    return see("/inventory")


@app.post("/inventory/loans/{loan_id}/return")
def return_loan(loan_id: int, day: Annotated[str, Form()]):
    with store.write() as conn:
        ledger.return_loan(conn, loan_id, parse_date(day, _("תאריך החזרה")))
    return see("/inventory")


@app.post("/inventory/loans/{loan_id}/delete")
def delete_loan(loan_id: int):
    with store.write() as conn:
        conn.execute("DELETE FROM loans WHERE id = ?", (loan_id,))
    return see("/inventory")


@app.get("/summary/{year}/pdf")
def summary_pdf(request: Request, year: int):
    refresh()
    with store.read() as conn:
        sm = ledger.year_summary(conn, year)
        settings = db.settings(conn)
    if request.state.role == RESIDENT:
        # Building totals only: no other apartment's name or payments, and not the stored copy.
        sm["apartments"] = []
        body = pdf.summary_pdf(sm, settings, today().strftime("%d/%m/%Y"), "")
        return Response(body, media_type="application/pdf",
                        headers={"content-disposition": f'inline; filename="summary-{year}.pdf"'})
    key = f"summaries/{year}.pdf"
    # Regenerated each time; bucket versioning keeps every copy that was sent out.
    body = pdf.summary_pdf(sm, settings, today().strftime("%d/%m/%Y"), store.location(key))
    store.put_file(key, body, "application/pdf")
    return Response(body, media_type="application/pdf",
                    headers={"content-disposition": f'inline; filename="summary-{year}.pdf"'})


# --- residents ------------------------------------------------------------------

@app.get("/me")
def my_apartment(request: Request, year: int | None = None, saved: bool = False):
    if request.state.apt is None:  # a treasurer has no apartment of their own here
        return RedirectResponse("/", 302)
    refresh()
    apt_id, current = request.state.apt, today().strftime("%Y-%m")
    year = year or today().year
    with store.read() as conn:
        apartment = conn.execute("SELECT * FROM apartments WHERE id = ?", (apt_id,)).fetchone()
        cells = ledger.grid(conn, year, current)
        balance = ledger.balances(conn)[apt_id]
        receipts = ledger.apartment_receipts(conn, apt_id)
    months = [(f"{year}-{m:02d}", cells.get((apt_id, f"{year}-{m:02d}"))) for m in range(1, 13)]
    return render(request, "me.html", a=apartment, balance=balance, months=months, receipts=receipts,
                  year=year, saved=saved)


@app.post("/me")
def save_my_apartment(request: Request, occupant: Annotated[str, Form()] = "", phone: Annotated[str, Form()] = ""):
    if request.state.apt is None:
        raise Forbidden()
    with store.write() as conn:
        ledger.update_contact(conn, request.state.apt, occupant=occupant, phone=phone)
    return see("/me?saved=1")


# --- users (a building's treasurer) ---------------------------------------------

def invite(request: Request, email: str, password: str, phone: str) -> dict:
    """The one-time password, ready to send. It is shown once and never stored. The
    text stays Hebrew, like every message sent out of the app."""
    site = auth.SITE_URL or str(request.base_url).rstrip("/")
    text = (f"שלום! נפתח לך חשבון במערכת ועד הבית.\nכניסה: {site}\nמשתמש: {email}\n"
            f"סיסמה חד-פעמית: {password}\nבכניסה הראשונה המערכת תבקש לבחור סיסמה חדשה.")
    return {"email": email, "password": password, "text": text, "phone": ledger.wa_phone(phone),
            "mailto": f"mailto:{email}?" + urlencode({"subject": "כניסה למערכת ועד הבית", "body": text},
                                                     quote_via=quote)}


def apartment_phone(apt_id: int | None) -> str:
    if apt_id is None:
        return ""
    with store.read() as conn:
        row = conn.execute("SELECT phone FROM apartments WHERE id = ?", (apt_id,)).fetchone()
    if row is None:
        raise Invalid(_("אין דירה {apt}", apt=apt_id))
    return row[0]


def already(email: str) -> str:
    return _("ל-{email} כבר יש כניסה למערכת: נוסף/ה עם הכניסה הקיימת. אם לא מצליחים להיכנס: \"סיסמה חדשה\".",
             email=email)


def users_page(request: Request, issued: dict | None = None, notice: str = "") -> Response:
    with control_store().read() as conn:
        rows = control.members(conn, request.state.tid)
    with store.read() as conn:
        apartments = conn.execute("SELECT * FROM apartments ORDER BY id").fetchall()
    return render(request, "users.html", users=rows, apartments=apartments, issued=issued, notice=notice)


@app.get("/users")
def users(request: Request):
    return users_page(request)


@app.post("/users")
def add_user(request: Request, email: Annotated[str, Form()], role: Annotated[str, Form()],
             apt_id: Annotated[str, Form()] = ""):
    apt = int(apt_id) if role == RESIDENT and apt_id.isdigit() else None
    phone = apartment_phone(apt)
    with control_store().write() as conn:
        email = control.add_member(conn, request.state.tid, email, role, apt, now())
        # Inside the write: if Cognito refuses, the membership is rolled back with it.
        password = auth.create_login(email, recover=not control.elsewhere(conn, request.state.tid, email))
    if password is None:
        return users_page(request, notice=already(email))
    return users_page(request, issued=invite(request, email, password, phone))


@app.post("/users/reset")
def reset_user(request: Request, email: Annotated[str, Form()]):
    with control_store().read() as conn:
        u = control.member(conn, request.state.tid, email)
        # Resetting a login that also belongs to another building would let this
        # building's treasurer into that one.
        if control.elsewhere(conn, request.state.tid, u["email"]):
            raise Invalid(_("{email} רשום/ה גם בבניין אחר. סיסמה חדשה: \"שכחתי סיסמה\" במסך הכניסה.", email=u["email"]))
    password = auth.reset_login(u["email"])
    return users_page(request, issued=invite(request, u["email"], password, apartment_phone(u["apt_id"])))


@app.post("/users/remove")
def remove_user(request: Request, email: Annotated[str, Form()]):
    if email.strip().lower() == request.state.user.lower():
        raise Invalid(_("אי אפשר להסיר את עצמך."))
    tid = request.state.tid
    with control_store().write() as conn:
        u = control.member(conn, tid, email)
        conn.execute("DELETE FROM members WHERE tid = ? AND email = ?", (tid, u["email"]))
        if not control.elsewhere(conn, tid, u["email"]):
            auth.disable_login(u["email"])
    return users_page(request, notice=_("{email} הוסר/ה.", email=u["email"]))


# --- the service owner (superadmin) ----------------------------------------------

def storage_usage() -> dict[str, dict]:
    """Size, file count and last save per building, from the bucket listing alone:
    no building's data is opened."""
    usage: dict[str, dict] = {}
    if S3:
        for page in S3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix="t/"):
            for obj in page.get("Contents", []):
                tid, _, rest = obj["Key"][2:].partition("/")
                u = usage.setdefault(tid, {"bytes": 0, "files": 0, "saved": ""})
                u["bytes"] += obj["Size"]
                u["files"] += 1
                if rest == "db/vaad.sqlite":
                    u["saved"] = obj["LastModified"].astimezone(TZ).strftime("%Y-%m-%d %H:%M")
        return usage
    root = os.path.join(DATA_DIR, "t")
    for tid in os.listdir(root) if os.path.isdir(root) else []:
        files = [os.path.join(d, f) for d, _, names in os.walk(os.path.join(root, tid)) for f in names]
        database = os.path.join(root, tid, "vaad.sqlite")
        usage[tid] = {"bytes": sum(os.path.getsize(f) for f in files), "files": len(files),
                      "saved": datetime.fromtimestamp(os.path.getmtime(database), TZ).strftime("%Y-%m-%d %H:%M")
                      if os.path.exists(database) else ""}
    return usage


def admin_page(request: Request, issued: dict | None = None, notice: str = "") -> Response:
    with control_store().read() as conn:
        buildings = control.overview(conn)
        logins = conn.execute("SELECT COUNT(DISTINCT email) FROM members").fetchone()[0]
    return render(request, "admin.html", tenants=buildings, usage=storage_usage(), logins=logins,
                  issued=issued, notice=notice)


@app.get("/admin")
def admin(request: Request):
    return admin_page(request)


@app.post("/admin/buildings")
def create_building(request: Request, name: Annotated[str, Form()], apartments: Annotated[int, Form()],
                    email: Annotated[str, Form()]):
    if not 1 <= apartments <= 500:
        raise Invalid(_("מספר דירות: בין 1 ל-500"))
    tid = control.new_tid()
    wrapped = control.new_tenant_key(master_key(), tid)[1]  # not `_, wrapped`: that would hide _() here
    with control_store().write() as conn:
        control.add_tenant(conn, tid, name, wrapped, now())
        email = control.add_member(conn, tid, email, TREASURER, None, now())
        # Checked above before anything is stored; if this fails, the control rows roll back.
        with building_store(tid, wrapped).write() as building:
            ledger.set_apartment_count(building, apartments)
            db.save_settings(building, {"building_name": name.strip()})
        password = auth.create_login(email, recover=not control.elsewhere(conn, tid, email))
    if password is None:
        return admin_page(request, notice=already(email))
    return admin_page(request, issued=invite(request, email, password, ""))


@app.get("/more")
def more(request: Request):
    return render(request, "more.html")


@app.get("/settings")
def settings_page(request: Request, saved: bool = False):
    with store.read() as conn:
        values = db.settings(conn)
    return render(request, "settings.html", s=values, saved=saved)


@app.post("/settings")
def save_settings(
    building_name: Annotated[str, Form()],
    start_period: Annotated[str, Form()],
    wa_receipt: Annotated[str, Form()],
    wa_statement: Annotated[str, Form()],
    wa_reminder: Annotated[str, Form()],
    wa_summary: Annotated[str, Form()],
    expense_categories: Annotated[str, Form()],
    building_address: Annotated[str, Form()] = "",
    treasurer_name: Annotated[str, Form()] = "",
):
    with store.write() as conn:
        db.save_settings(conn, {
            "building_name": building_name.strip(),
            "building_address": building_address.strip(),
            "treasurer_name": treasurer_name.strip(),
            "start_period": ledger.check_period(start_period),
            "wa_receipt": wa_receipt.strip(),
            "wa_statement": wa_statement.strip(),
            "wa_reminder": wa_reminder.strip(),
            "wa_summary": wa_summary.strip(),
            "expense_categories": "\n".join(c.strip() for c in expense_categories.splitlines() if c.strip()),
        })
    return see("/settings?saved=1")


handler = Mangum(app, lifespan="off")
