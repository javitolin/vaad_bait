import calendar
import re
import secrets
import sqlite3
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import db
from i18n import _

FIRST_RECEIPT = 1000

ACCOUNT = {"transfer": "bank", "cheque": "bank", "cash": "treasurer", "bit": "treasurer", "offset": "treasurer"}
METHOD_HE = {"transfer": "העברה בנקאית", "cheque": "צ׳ק", "cash": "מזומן", "bit": "ביט", "offset": "קיזוז"}
METHOD_SHORT = {**METHOD_HE, "transfer": "העברה"}
MONTHS_HE = ("ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני",
             "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר")
PERIOD = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
# The only kinds of file the app stores for a user: a photo or scan, or a PDF.
FILE_EXTENSIONS = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
                   "image/heic": "heic"}


class Invalid(ValueError):
    """Input the treasurer has to fix; the message, already in the reader's language, is shown as is."""


def parse_money(text: str) -> int:
    try:
        value = Decimal(str(text).replace(",", "").replace("₪", "").strip() or "0")
    except InvalidOperation:
        raise Invalid(_("סכום לא תקין: {text}", text=text)) from None
    if value != value.quantize(Decimal("0.01")):
        raise Invalid(_("סכום עם יותר משתי ספרות אחרי הנקודה: {text}", text=text))
    return int(value * 100)


def money(agorot: int) -> str:
    sign = "-" if agorot < 0 else ""
    whole, cents = divmod(abs(agorot), 100)
    return f"{sign}{whole:,}.{cents:02d}"


def check_period(period: str) -> str:
    if not PERIOD.match(period or ""):
        raise Invalid(_("חודש לא תקין: {period}", period=period))
    return period


def period_add(period: str, months: int) -> str:
    year, month = divmod(int(period[:4]) * 12 + int(period[5:]) - 1 + months, 12)
    return f"{year:04d}-{month + 1:02d}"


def date_add_months(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def period_he(period: str, names: tuple[str, ...] = MONTHS_HE) -> str:
    return f"{names[int(period[5:]) - 1]} {period[:4]}"


def covers(period: str, months: int) -> list[str]:
    return [period_add(period, i) for i in range(months)]


def periods_he(period: str, months: int = 1, names: tuple[str, ...] = MONTHS_HE) -> str:
    last = period_add(period, months - 1)
    if last == period:
        return period_he(period, names)
    start = names[int(period[5:]) - 1] if last[:4] == period[:4] else period_he(period, names)
    return f"{start}–{period_he(last, names)}"


def date_he(iso: str) -> str:
    return date.fromisoformat(iso[:10]).strftime("%d/%m/%Y")


def fill(template: str, values: dict) -> str:
    """Replace known {placeholders}; anything else is left exactly as typed."""
    return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m[1], m[0])), template)


def wa_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return "972" + digits[1:] if digits.startswith("0") else digits


# --- dues -------------------------------------------------------------------

def missing_dues(conn: sqlite3.Connection, through: str) -> list[tuple[int, str]]:
    start = db.settings(conn).get("start_period") or through
    have = {tuple(row) for row in conn.execute("SELECT apt_id, period FROM charges WHERE kind = 'dues'")}
    apartments = [row[0] for row in conn.execute("SELECT id FROM apartments")]
    missing, period = [], start
    while period <= through:
        missing += [(apt, period) for apt in apartments if (apt, period) not in have]
        period = period_add(period, 1)
    return missing


def ensure_dues(conn: sqlite3.Connection, through: str) -> None:
    conn.executemany(
        "INSERT INTO charges (apt_id, period, kind, amount) "
        "SELECT id, ?, 'dues', monthly_fee FROM apartments WHERE id = ?",
        [(period, apt) for apt, period in missing_dues(conn, through)],
    )


def balances(conn: sqlite3.Connection) -> dict[int, int]:
    """Positive = the apartment owes the ועד."""
    return dict(conn.execute("""
        SELECT a.id,
               COALESCE((SELECT SUM(amount) FROM charges c WHERE c.apt_id = a.id), 0)
             - COALESCE((SELECT SUM(amount) FROM payments p WHERE p.apt_id = a.id AND p.status = 'cleared'), 0)
        FROM apartments a
    """).fetchall())


def arrears(conn: sqlite3.Connection) -> list[dict]:
    """Apartments that still owe once what is already in hand (marked, not processed) is counted."""
    held = dict(conn.execute("SELECT apt_id, SUM(amount) FROM payments WHERE status = 'held' GROUP BY apt_id").fetchall())
    apartments = {a["id"]: a for a in conn.execute("SELECT * FROM apartments")}
    return [{"apartment": apartments[apt_id], "owed": balance - held.get(apt_id, 0)}
            for apt_id, balance in sorted(balances(conn).items())
            if balance - held.get(apt_id, 0) > 0]


def grid(conn: sqlite3.Connection, year: int, current: str) -> dict[tuple[int, str], dict]:
    """Per apartment and month: what is due, what came in, and what is still to process."""
    cells: dict[tuple[int, str], dict] = {}

    def cell(apt: int, period: str) -> dict:
        return cells.setdefault((apt, period), {
            "due": 0, "paid": 0, "held_id": None, "method": None, "cheque_no": None,
            "receipt": None, "bounced": False, "covers": None,
        })

    prefix = f"{year:04d}-%"
    for apt, period, amount in conn.execute(
        "SELECT apt_id, period, amount FROM charges WHERE kind = 'dues' AND period LIKE ?", (prefix,)
    ):
        cell(apt, period)["due"] = amount
    # From a year back: a payment that starts last year can cover months of this one.
    for p in conn.execute("""
        SELECT p.id, p.apt_id, p.period, p.months, p.amount, p.method, p.status, p.cheque_no, r.no AS receipt
        FROM payments p LEFT JOIN receipts r ON r.payment_id = p.id AND r.voided_at IS NULL
        WHERE p.period BETWEEN ? AND ? ORDER BY p.id
    """, (f"{year - 1:04d}-01", f"{year:04d}-12")):
        share, extra = divmod(p["amount"], p["months"])
        for i, period in enumerate(covers(p["period"], p["months"])):
            if not period.startswith(f"{year:04d}-"):
                continue
            c = cell(p["apt_id"], period)
            if p["months"] > 1:
                c["covers"] = (p["period"], p["months"])  # shown in the reader's language
            if p["status"] == "cleared":
                c["paid"] += share + (extra if i == 0 else 0)
                c["method"] = c["method"] or p["method"]
                c["receipt"] = c["receipt"] or p["receipt"]
            elif p["status"] == "held" and c["held_id"] is None:
                c["held_id"], c["method"], c["cheque_no"] = p["id"], p["method"], p["cheque_no"]
            elif p["status"] == "bounced":
                c["bounced"] = True

    for (apt, period), c in cells.items():
        if c["held_id"]:
            c["status"] = "received"
        elif c["paid"] and c["paid"] >= c["due"]:
            c["status"] = "paid"
        elif c["paid"]:
            c["status"] = "partial"
        elif c["due"] and period <= current:
            c["status"] = "missing"
        else:
            c["status"] = ""
    return cells


# --- payments and receipts ----------------------------------------------------

def apartment_name(apartment: sqlite3.Row) -> str:
    return apartment["occupant"] or apartment["owner"]


def _apartment(conn: sqlite3.Connection, apt_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM apartments WHERE id = ?", (apt_id,)).fetchone()
    if row is None:
        raise Invalid(_("אין דירה {apt}", apt=apt_id))
    return row


def record_payment(conn: sqlite3.Connection, *, apt_id: int, period: str, amount: int, method: str,
                   paid_on: date, now: datetime, cheque_no: str = "", deposited: bool = True, note: str = "") -> int | None:
    """Returns the receipt number, or None for a cheque that is only held so far."""
    apartment = _apartment(conn, apt_id)
    check_period(period)
    if method not in ACCOUNT:
        raise Invalid(_("אמצעי תשלום לא מוכר: {method}", method=method))
    if amount <= 0:
        raise Invalid(_("הסכום חייב להיות גדול מאפס"))
    cheque_no = cheque_no.strip()
    status = "held" if method == "cheque" and not deposited else "cleared"
    if method == "cheque" and status == "cleared" and not cheque_no:
        raise Invalid(_("חסר מספר צ׳ק"))
    payment_id = conn.execute(
        "INSERT INTO payments (apt_id, date, amount, method, account, period, cheque_no, status, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (apt_id, paid_on.isoformat(), amount, method, ACCOUNT[method], period,
         cheque_no if method == "cheque" and cheque_no else None,
         status, note.strip()),
    ).lastrowid
    return issue_receipt(conn, payment_id, now) if status == "cleared" else None


def issue_receipt(conn: sqlite3.Connection, payment_id: int, now: datetime) -> int:
    no = conn.execute("SELECT COALESCE(MAX(no), ?) + 1 FROM receipts", (FIRST_RECEIPT - 1,)).fetchone()[0]
    conn.execute(
        "INSERT INTO receipts (no, payment_id, s3_key, issued_at) VALUES (?, ?, ?, ?)",
        (no, payment_id, f"receipts/{now.year}/{no}.pdf", now.isoformat(timespec="seconds")),
    )
    return no


def void_receipt(conn: sqlite3.Connection, no: int, reason: str, now: datetime) -> None:
    if not reason.strip():
        raise Invalid(_("חובה לכתוב סיבת ביטול"))
    row = conn.execute("SELECT payment_id, s3_key, voided_at FROM receipts WHERE no = ?", (no,)).fetchone()
    if row is None:
        raise Invalid(_("אין קבלה {no}", no=no))
    if row["voided_at"]:
        raise Invalid(_("קבלה {no} כבר מבוטלת", no=no))
    # A new key, so the PDF the resident already has stays untouched in S3.
    conn.execute(
        "UPDATE receipts SET voided_at = ?, void_reason = ?, s3_key = ? WHERE no = ?",
        (now.isoformat(timespec="seconds"), reason.strip(), row["s3_key"].replace(".pdf", "-void.pdf"), no),
    )
    # A bounced cheque keeps 'bounced'; anything else stops counting as paid.
    conn.execute("UPDATE payments SET status = 'void' WHERE id = ? AND status = 'cleared'", (row["payment_id"],))


def receipt(conn: sqlite3.Connection, no: int) -> dict:
    row = conn.execute("""
        SELECT r.*, p.apt_id, p.date, p.amount, p.method, p.period, p.months, p.cheque_no, p.note,
               COALESCE(NULLIF(a.occupant, ''), a.owner) AS name, a.phone
        FROM receipts r JOIN payments p ON p.id = r.payment_id JOIN apartments a ON a.id = p.apt_id
        WHERE r.no = ?
    """, (no,)).fetchone()
    if row is None:
        raise Invalid(_("אין קבלה {no}", no=no))
    return dict(row)


def recent_receipts(conn: sqlite3.Connection, limit: int = 100) -> list[sqlite3.Row]:
    return conn.execute("""
        SELECT r.no, r.issued_at, r.voided_at, p.apt_id, p.amount, p.method, p.period,
               COALESCE(NULLIF(a.occupant, ''), a.owner) AS name
        FROM receipts r JOIN payments p ON p.id = r.payment_id JOIN apartments a ON a.id = p.apt_id
        ORDER BY r.no DESC LIMIT ?
    """, (limit,)).fetchall()


def apartment_receipts(conn: sqlite3.Connection, apt_id: int) -> list[sqlite3.Row]:
    return conn.execute("""
        SELECT r.no, r.issued_at, r.voided_at, p.amount, p.method, p.period, p.months
        FROM receipts r JOIN payments p ON p.id = r.payment_id
        WHERE p.apt_id = ? ORDER BY r.no DESC
    """, (apt_id,)).fetchall()


# --- marks, cheques and processing ---------------------------------------------

def mark(conn: sqlite3.Connection, apt_id: int, period: str, method: str, today: date, months: int = 1) -> int:
    """Received, details later: one tap on the grid. No receipt until it is processed."""
    apartment = _apartment(conn, apt_id)
    check_period(period)
    if method not in ACCOUNT:
        raise Invalid(_("אמצעי תשלום לא מוכר: {method}", method=method))
    if not 1 <= months <= 12:
        raise Invalid(_("מספר חודשים לא תקין: {months}", months=months))
    if apartment["monthly_fee"] <= 0:
        raise Invalid(_("לדירה {apt} אין דמי ועד", apt=apt_id))
    taken = {p for row in conn.execute(
        "SELECT period, months FROM payments WHERE apt_id = ? AND status IN ('held', 'cleared')", (apt_id,)
    ) for p in covers(row["period"], row["months"])}
    clash = [p for p in covers(period, months) if p in taken]
    if clash:
        raise Invalid(_("דירה {apt} כבר מסומנת ל{month}", apt=apt_id,
                        month=period_he(clash[0], tuple(map(_, MONTHS_HE)))))
    return conn.execute(
        "INSERT INTO payments (apt_id, date, amount, method, account, period, months, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'held')",
        (apt_id, today.isoformat(), apartment["monthly_fee"] * months, method, ACCOUNT[method], period, months),
    ).lastrowid


def _held(conn: sqlite3.Connection, payment_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if row is None or row["status"] != "held":
        raise Invalid(_("התשלום כבר טופל או לא קיים"))
    return row


def unmark(conn: sqlite3.Connection, payment_id: int) -> None:
    # Only a held payment has no receipt yet, so nothing a resident holds disappears.
    _held(conn, payment_id)
    conn.execute("DELETE FROM payments WHERE id = ?", (payment_id,))


def set_cheque_no(conn: sqlite3.Connection, payment_id: int, cheque_no: str) -> None:
    row = _held(conn, payment_id)
    if row["method"] != "cheque":
        raise Invalid(_("רק לצ׳ק יש מספר"))
    if not cheque_no.strip():
        raise Invalid(_("חסר מספר צ׳ק"))
    conn.execute("UPDATE payments SET cheque_no = ? WHERE id = ?", (cheque_no.strip(), payment_id))


def clear_payment(conn: sqlite3.Connection, payment_id: int, today: date, now: datetime) -> int:
    """Deposit a cheque or confirm a transfer/cash: the receipt is issued here."""
    row = _held(conn, payment_id)
    if row["method"] == "cheque" and not row["cheque_no"]:
        raise Invalid(_("קודם להוסיף את מספר הצ׳ק"))
    conn.execute("UPDATE payments SET status = 'cleared', date = ? WHERE id = ?", (today.isoformat(), payment_id))
    return issue_receipt(conn, payment_id, now)


def held_payments(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("""
        SELECT p.*, COALESCE(NULLIF(a.occupant, ''), a.owner) AS name
        FROM payments p JOIN apartments a ON a.id = p.apt_id
        WHERE p.status = 'held' ORDER BY p.period, p.apt_id
    """).fetchall()


def bounce_cheque(conn: sqlite3.Connection, payment_id: int, now: datetime) -> None:
    row = conn.execute("SELECT status FROM payments WHERE id = ? AND method = 'cheque'", (payment_id,)).fetchone()
    if row is None:
        raise Invalid(_("אין צ׳ק {no}", no=payment_id))
    if row["status"] == "bounced":
        raise Invalid(_("הצ׳ק כבר מסומן כחוזר"))
    conn.execute("UPDATE payments SET status = 'bounced' WHERE id = ?", (payment_id,))
    no = conn.execute(
        "SELECT no FROM receipts WHERE payment_id = ? AND voided_at IS NULL", (payment_id,)
    ).fetchone()
    if no:
        void_receipt(conn, no[0], "צ׳ק חזר", now)


def deposit_due(conn: sqlite3.Connection, today: date, now: datetime) -> list[int]:
    """Deposits every numbered cheque held for this month or earlier."""
    due = conn.execute(
        "SELECT id FROM payments WHERE status = 'held' AND method = 'cheque' AND cheque_no IS NOT NULL "
        "AND period <= ? ORDER BY period, apt_id",
        (today.strftime("%Y-%m"),),
    ).fetchall()
    return [clear_payment(conn, row[0], today, now) for row in due]


# --- apartments ---------------------------------------------------------------

def update_apartment(conn: sqlite3.Connection, apt_id: int, *, owner: str, occupant: str, phone: str,
                     monthly_fee: int, default_method: str, opening: int) -> None:
    _apartment(conn, apt_id)
    if default_method not in ACCOUNT:
        raise Invalid(_("אמצעי תשלום לא מוכר: {method}", method=default_method))
    if monthly_fee < 0:
        raise Invalid(_("דמי ועד לא יכולים להיות שליליים"))
    conn.execute(
        "UPDATE apartments SET owner = ?, occupant = ?, phone = ?, monthly_fee = ?, default_method = ? WHERE id = ?",
        (owner.strip(), occupant.strip(), phone.strip(), monthly_fee, default_method, apt_id),
    )
    conn.execute("DELETE FROM charges WHERE apt_id = ? AND kind = 'opening'", (apt_id,))
    if opening:
        conn.execute(
            "INSERT INTO charges (apt_id, period, kind, amount, note) VALUES (?, ?, 'opening', ?, 'יתרת פתיחה')",
            (apt_id, db.settings(conn)["start_period"], opening),
        )


def update_contact(conn: sqlite3.Connection, apt_id: int, *, occupant: str, phone: str) -> None:
    """The part of an apartment its resident may change."""
    _apartment(conn, apt_id)
    occupant, phone = occupant.strip(), phone.strip()
    if len(occupant) > 60:
        raise Invalid(_("השם ארוך מדי"))
    if not re.fullmatch(r"[0-9+\- ]{0,20}", phone):
        raise Invalid(_("טלפון: ספרות בלבד"))
    conn.execute("UPDATE apartments SET occupant = ?, phone = ? WHERE id = ?", (occupant, phone, apt_id))


def set_apartment_count(conn: sqlite3.Connection, count: int) -> None:
    """For a new building, whose database starts with db.APARTMENTS apartments."""
    conn.execute("DELETE FROM apartments WHERE id > ?", (count,))
    conn.executemany("INSERT OR IGNORE INTO apartments (id, monthly_fee) VALUES (?, ?)",
                     [(n, db.DEFAULT_FEE) for n in range(1, count + 1)])


def opening_balances(conn: sqlite3.Connection) -> dict[int, int]:
    return dict(conn.execute("SELECT apt_id, amount FROM charges WHERE kind = 'opening'").fetchall())


# --- expenses, transfers and the two accounts -------------------------------------

ACCOUNTS = {"bank": "חשבון הבנק", "treasurer": "קופת גזבר"}


def add_expense(conn: sqlite3.Connection, *, day: date, vendor: str, category: str, amount: int,
                account: str, note: str = "") -> int:
    if account not in ACCOUNTS:
        raise Invalid(_("חשבון לא מוכר: {account}", account=account))
    if amount <= 0:
        raise Invalid(_("הסכום חייב להיות גדול מאפס"))
    if not category.strip():
        raise Invalid(_("חסרה קטגוריה"))
    return conn.execute(
        "INSERT INTO expenses (date, vendor, category, amount, account, note) VALUES (?, ?, ?, ?, ?, ?)",
        (day.isoformat(), vendor.strip(), category.strip(), amount, account, note.strip()),
    ).lastrowid


def attach_file(conn: sqlite3.Connection, expense_id: int, name: str, content_type: str) -> str:
    """Reserves the key for a vendor receipt; the caller stores the bytes under it."""
    row = conn.execute("SELECT date FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if row is None:
        raise Invalid(_("אין הוצאה {no}", no=expense_id))
    n = conn.execute("SELECT COUNT(*) FROM expense_files WHERE expense_id = ?", (expense_id,)).fetchone()[0] + 1
    extension = FILE_EXTENSIONS.get(content_type)
    if extension is None:
        raise Invalid(_("אפשר לצרף תמונה או PDF בלבד"))
    key = f"expenses/{row['date'][:4]}/{expense_id}-{n}.{extension}"
    conn.execute("INSERT INTO expense_files (expense_id, s3_key, content_type, name) VALUES (?, ?, ?, ?)",
                 (expense_id, key, content_type, name))
    return key


def expense_file(conn: sqlite3.Connection, file_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM expense_files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        raise Invalid(_("הקובץ לא נמצא"))
    return row


def expenses(conn: sqlite3.Connection, year: int) -> list[dict]:
    files: dict[int, list] = {}
    for f in conn.execute("SELECT * FROM expense_files ORDER BY id"):
        files.setdefault(f["expense_id"], []).append(f)
    return [{**dict(e), "files": files.get(e["id"], [])} for e in conn.execute(
        "SELECT * FROM expenses WHERE date LIKE ? ORDER BY date DESC, id DESC", (f"{year:04d}-%",))]


def delete_expense(conn: sqlite3.Connection, expense_id: int) -> None:
    # The attached files stay in S3: nothing in the app deletes stored documents.
    conn.execute("DELETE FROM expense_files WHERE expense_id = ?", (expense_id,))
    conn.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))


def add_document(conn: sqlite3.Connection, *, title: str, category: str, apt_id: int | None, name: str,
                 content_type: str, day: date, note: str = "") -> str:
    """Records a document and returns the key to store its bytes under; the caller stores them."""
    extension = FILE_EXTENSIONS.get(content_type)
    if extension is None:
        raise Invalid(_("אפשר לצרף תמונה או PDF בלבד"))
    title, category = title.strip() or name.rsplit(".", 1)[0].strip(), category.strip()
    if not title:
        raise Invalid(_("חסרה כותרת"))
    if not category:
        raise Invalid(_("חסרה קטגוריה"))
    if apt_id is not None and conn.execute("SELECT 1 FROM apartments WHERE id = ?", (apt_id,)).fetchone() is None:
        raise Invalid(_("אין דירה {apt}", apt=apt_id))
    # Random, not numbered: a deleted document's file stays in storage and its id can come round again.
    key = f"documents/{secrets.token_hex(12)}.{extension}"
    conn.execute(
        "INSERT INTO documents (title, category, apt_id, s3_key, content_type, name, added_on, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (title, category, apt_id, key, content_type, name, day.isoformat(), note.strip()))
    return key


def documents(conn: sqlite3.Connection, category: str = "", apt_id: int | None = None) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM documents WHERE (? = '' OR category = ?) AND (? IS NULL OR apt_id = ?) "
        "ORDER BY category, apt_id IS NULL, apt_id, id", (category, category, apt_id, apt_id)).fetchall()


def apartments_with_documents(conn: sqlite3.Connection, category: str) -> set[int]:
    return {r[0] for r in conn.execute(
        "SELECT DISTINCT apt_id FROM documents WHERE category = ? AND apt_id IS NOT NULL", (category,))}


def document(conn: sqlite3.Connection, document_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if row is None:
        raise Invalid(_("הקובץ לא נמצא"))
    return row


def delete_document(conn: sqlite3.Connection, document_id: int) -> None:
    # The file stays in S3, as with an expense's: nothing in the app deletes stored documents.
    conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))


def add_recurring(conn: sqlite3.Connection, *, category: str, vendor: str, amount: int, account: str,
                  day: int, start_period: str, months: int | None, note: str = "") -> int:
    if account not in ACCOUNTS:
        raise Invalid(_("חשבון לא מוכר: {account}", account=account))
    if amount <= 0:
        raise Invalid(_("הסכום חייב להיות גדול מאפס"))
    if not 1 <= day <= 31:
        raise Invalid(_("יום בחודש צריך להיות בין 1 ל-31"))
    if months is not None and months <= 0:
        raise Invalid(_("מספר החודשים צריך להיות חיובי, או ריק ללא הגבלה"))
    if not category.strip():
        raise Invalid(_("חסרה קטגוריה"))
    return conn.execute(
        "INSERT INTO recurring (category, vendor, amount, account, day, start_period, months, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (category.strip(), vendor.strip(), amount, account, day, check_period(start_period), months, note.strip()),
    ).lastrowid


def recurring_rules(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("""
        SELECT r.*, (SELECT COUNT(*) FROM expenses e WHERE e.recurring_id = r.id) AS made
        FROM recurring r ORDER BY r.start_period, r.id
    """)]


def stop_recurring(conn: sqlite3.Connection, rule_id: int) -> None:
    conn.execute("DELETE FROM recurring WHERE id = ?", (rule_id,))


def missing_recurring(conn: sqlite3.Connection, today: date) -> list[tuple[sqlite3.Row, date]]:
    """Each rule's months whose day has come and that have no expense yet."""
    have = {tuple(row) for row in conn.execute(
        "SELECT recurring_id, substr(date, 1, 7) FROM expenses WHERE recurring_id IS NOT NULL")}
    missing = []
    for rule in conn.execute("SELECT * FROM recurring"):
        i = 0
        while rule["months"] is None or i < rule["months"]:
            period = period_add(rule["start_period"], i)
            year, month = int(period[:4]), int(period[5:])
            day = date(year, month, min(rule["day"], calendar.monthrange(year, month)[1]))
            if day > today:
                break
            if (rule["id"], period) not in have:
                missing.append((rule, day))
            i += 1
    return missing


def ensure_recurring(conn: sqlite3.Connection, today: date) -> None:
    for rule, day in missing_recurring(conn, today):
        conn.execute(
            "INSERT OR IGNORE INTO expenses (date, vendor, category, amount, account, note, recurring_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (day.isoformat(), rule["vendor"], rule["category"], rule["amount"], rule["account"], rule["note"], rule["id"]),
        )


def add_income(conn: sqlite3.Connection, *, day: date, description: str, amount: int, account: str,
               note: str = "") -> None:
    if account not in ACCOUNTS:
        raise Invalid(_("חשבון לא מוכר: {account}", account=account))
    if amount <= 0:
        raise Invalid(_("הסכום חייב להיות גדול מאפס"))
    if not description.strip():
        raise Invalid(_("חסר תיאור"))
    conn.execute("INSERT INTO incomes (date, description, amount, account, note) VALUES (?, ?, ?, ?, ?)",
                 (day.isoformat(), description.strip(), amount, account, note.strip()))


def _stock(conn: sqlite3.Connection, item_id: int) -> tuple[int, int]:
    """How many of an item the building has, and how many of those are out."""
    row = conn.execute("SELECT qty, COALESCE((SELECT SUM(qty) FROM loans WHERE item_id = items.id "
                       "AND returned_on IS NULL), 0) FROM items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise Invalid(_("אין פריט {id}", id=item_id))
    return row[0], row[1]


def _item_fields(name: str, qty: int) -> None:
    if not name.strip():
        raise Invalid(_("חסר: {label}", label=_("שם הפריט")))
    if qty <= 0:
        raise Invalid(_("הכמות חייבת להיות גדולה מאפס"))


def add_item(conn: sqlite3.Connection, *, name: str, qty: int, kept_at: str = "", note: str = "") -> None:
    _item_fields(name, qty)
    try:
        conn.execute("INSERT INTO items (name, qty, kept_at, note) VALUES (?, ?, ?, ?)",
                     (name.strip(), qty, kept_at.strip(), note.strip()))
    except sqlite3.IntegrityError:
        raise Invalid(_("כבר יש פריט בשם {name}", name=name.strip())) from None


def update_item(conn: sqlite3.Connection, item_id: int, *, name: str, qty: int, kept_at: str, note: str) -> None:
    _item_fields(name, qty)
    out = _stock(conn, item_id)[1]
    if qty < out:
        raise Invalid(_("{n} כבר בחוץ, אי אפשר להקטין את הכמות מתחת לזה", n=out))
    try:
        conn.execute("UPDATE items SET name = ?, qty = ?, kept_at = ?, note = ? WHERE id = ?",
                     (name.strip(), qty, kept_at.strip(), note.strip(), item_id))
    except sqlite3.IntegrityError:
        raise Invalid(_("כבר יש פריט בשם {name}", name=name.strip())) from None


def lend(conn: sqlite3.Connection, item_id: int, *, holder: str, qty: int, day: date, note: str = "") -> None:
    have, out = _stock(conn, item_id)
    if not holder.strip():
        raise Invalid(_("חסר: {label}", label=_("למי")))
    if qty <= 0:
        raise Invalid(_("הכמות חייבת להיות גדולה מאפס"))
    if qty > have - out:
        raise Invalid(_("אין מספיק במקום: נשארו {n}", n=have - out))
    conn.execute("INSERT INTO loans (item_id, qty, holder, lent_on, note) VALUES (?, ?, ?, ?, ?)",
                 (item_id, qty, holder.strip(), day.isoformat(), note.strip()))


def return_loan(conn: sqlite3.Connection, loan_id: int, day: date) -> None:
    row = conn.execute("SELECT lent_on FROM loans WHERE id = ? AND returned_on IS NULL", (loan_id,)).fetchone()
    if row is None:
        raise Invalid(_("הרישום לא נמצא או שכבר סומן כהוחזר"))
    if day.isoformat() < row["lent_on"]:
        raise Invalid(_("תאריך ההחזרה לפני תאריך המסירה"))
    conn.execute("UPDATE loans SET returned_on = ? WHERE id = ?", (day.isoformat(), loan_id))


def add_transfer(conn: sqlite3.Connection, *, day: date, from_account: str, amount: int,
                 cheque_no: str = "", note: str = "") -> None:
    if from_account not in ACCOUNTS:
        raise Invalid(_("חשבון לא מוכר: {account}", account=from_account))
    if amount <= 0:
        raise Invalid(_("הסכום חייב להיות גדול מאפס"))
    to_account = "treasurer" if from_account == "bank" else "bank"
    conn.execute(
        "INSERT INTO transfers (date, from_account, to_account, amount, cheque_no, note) VALUES (?, ?, ?, ?, ?, ?)",
        (day.isoformat(), from_account, to_account, amount, cheque_no.strip() or None, note.strip()),
    )


def account_balances(conn: sqlite3.Connection, as_of: str = "9999-12-31") -> dict[str, int] | None:
    """Opening + money in - money out since accounts_start; None until the openings are set."""
    s = db.settings(conn)
    start = s.get("accounts_start")
    if not start:
        return None
    window = (start, as_of)
    result = {}
    for account in ACCOUNTS:
        income = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM payments WHERE account = ? AND status = 'cleared' "
            "AND date BETWEEN ? AND ?", (account, *window)).fetchone()[0]
        income += conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM incomes WHERE account = ? AND date BETWEEN ? AND ?",
            (account, *window)).fetchone()[0]
        spent = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE account = ? AND date BETWEEN ? AND ?",
            (account, *window)).fetchone()[0]
        moved_in = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transfers WHERE to_account = ? AND date BETWEEN ? AND ?",
            (account, *window)).fetchone()[0]
        moved_out = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transfers WHERE from_account = ? AND date BETWEEN ? AND ?",
            (account, *window)).fetchone()[0]
        result[account] = int(s[f"opening_{account}"]) + income - spent + moved_in - moved_out
    return result


def record_bank_statement(conn: sqlite3.Connection, day: date, balance: int) -> None:
    conn.execute("INSERT INTO bank_statements (date, balance) VALUES (?, ?) "
                 "ON CONFLICT(date) DO UPDATE SET balance = excluded.balance", (day.isoformat(), balance))


def reconciliation(conn: sqlite3.Connection) -> dict | None:
    """The latest paper statement against what the books say the bank held that day."""
    row = conn.execute("SELECT * FROM bank_statements ORDER BY date DESC LIMIT 1").fetchone()
    books = account_balances(conn, row["date"]) if row else None
    if not row or books is None:
        return None
    return {"date": row["date"], "statement": row["balance"], "books": books["bank"],
            "difference": row["balance"] - books["bank"]}


# --- per-apartment statement and the yearly summary --------------------------------

def statement(conn: sqlite3.Connection, apt_id: int, year: int) -> dict:
    apartment = _apartment(conn, apt_id)
    every = conn.execute("""
        SELECT p.*, r.no AS receipt FROM payments p
        LEFT JOIN receipts r ON r.payment_id = p.id AND r.voided_at IS NULL
        WHERE p.apt_id = ? AND p.status IN ('cleared', 'held') ORDER BY p.id
    """, (apt_id,)).fetchall()
    months = []
    for m in range(1, 13):
        period = f"{year:04d}-{m:02d}"
        due = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM charges WHERE apt_id = ? AND period = ? "
                           "AND kind = 'dues'", (apt_id, period)).fetchone()[0]
        payments = [p for p in every if p["period"] == period]
        # A later month of a multi-month payment: listed once, under the month it starts.
        covered_by = next((p["period"] for p in every
                           if p["period"] < period and period in covers(p["period"], p["months"])), None)
        months.append({"period": period, "due": due, "payments": payments, "covered_by": covered_by,
                       "paid": sum(p["amount"] for p in payments if p["status"] == "cleared")})
    return {
        "apartment": apartment,
        "name": apartment_name(apartment),
        "year": year,
        "months": months,
        "due": sum(m["due"] for m in months),
        "paid": sum(m["paid"] for m in months),
        "balance": balances(conn)[apt_id],
    }


def year_summary(conn: sqlite3.Connection, year: int) -> dict:
    prefix = f"{year:04d}-%"
    rows = []
    for a in conn.execute("SELECT * FROM apartments ORDER BY id"):
        paid = conn.execute("SELECT period, months, amount FROM payments "
                            "WHERE apt_id = ? AND status = 'cleared' AND period LIKE ?", (a["id"], prefix)).fetchall()
        months = {m for p in paid for m in covers(p["period"], p["months"]) if m.startswith(f"{year:04d}-")}
        due = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM charges WHERE apt_id = ? AND kind = 'dues' "
                           "AND period LIKE ?", (a["id"], prefix)).fetchone()[0]
        rows.append({"apt": a["id"], "name": apartment_name(a), "months": len(months),
                     "paid": sum(p["amount"] for p in paid), "due": due})
    by_category = conn.execute(
        "SELECT category, SUM(amount) AS amount FROM expenses WHERE date LIKE ? GROUP BY category ORDER BY amount DESC",
        (prefix,)).fetchall()
    other = conn.execute(
        "SELECT description, SUM(amount) AS amount FROM incomes WHERE date LIKE ? GROUP BY description ORDER BY amount DESC",
        (prefix,)).fetchall()
    income = sum(r["paid"] for r in rows)
    other_income = sum(o["amount"] for o in other)
    spent = sum(c["amount"] for c in by_category)
    return {"year": year, "apartments": rows, "income": income, "other": other, "other_income": other_income,
            "expenses": by_category, "spent": spent, "net": income + other_income - spent,
            "accounts": account_balances(conn, f"{year:04d}-12-31")}
