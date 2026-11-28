"""The service-wide database: which buildings exist and who belongs to which.

It holds no building's books, only emails, roles and each building's data key,
wrapped (encrypted) by the master key. The building ID is bound into the
wrapping, so a key row copied onto another building does not unwrap.
"""
import os
import re
import secrets
import sqlite3
from datetime import datetime

from i18n import _
from ledger import Invalid
from store import seal, unseal

TREASURER, VIEWER, RESIDENT = "treasurer", "viewer", "resident"
# Local files are not encrypted; this only wraps the building keys in .devdata.
DEV_MASTER = b"dev-only-master-key-not-a-secret"
ROLES_HE = {TREASURER: "גזבר", VIEWER: "צפייה בלבד", RESIDENT: "דייר"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  id          TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  wrapped_key BLOB NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
  email      TEXT NOT NULL COLLATE NOCASE,
  tid        TEXT NOT NULL REFERENCES tenants(id),
  role       TEXT NOT NULL CHECK (role IN ('treasurer','viewer','resident')),
  -- An apartment of that building's own database; checked there when added.
  apt_id     INTEGER,
  created_at TEXT NOT NULL,
  PRIMARY KEY (email, tid),
  CHECK ((role = 'resident') = (apt_id IS NOT NULL))
);
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def new_tenant_key(master: bytes, tid: str) -> tuple[bytes, bytes]:
    """A fresh data key for a building, and the same key wrapped for storing."""
    key = os.urandom(32)
    return key, seal(master, key, f"tenant:{tid}")


def unwrap(master: bytes, tid: str, wrapped: bytes) -> bytes:
    return unseal(master, wrapped, f"tenant:{tid}")


def new_tid() -> str:
    return secrets.token_hex(6)


def add_tenant(conn: sqlite3.Connection, tid: str, name: str, wrapped: bytes, now: datetime) -> None:
    if not name.strip():
        raise Invalid(_("חסר שם בניין"))
    conn.execute("INSERT INTO tenants (id, name, wrapped_key, created_at) VALUES (?, ?, ?, ?)",
                 (tid, name.strip(), wrapped, now.isoformat(timespec="seconds")))


def memberships(conn: sqlite3.Connection, email: str) -> list[sqlite3.Row]:
    return conn.execute("""
        SELECT m.tid, m.role, m.apt_id, t.name, t.wrapped_key FROM members m JOIN tenants t ON t.id = m.tid
        WHERE m.email = ? ORDER BY t.created_at, t.id
    """, (email,)).fetchall()


def members(conn: sqlite3.Connection, tid: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM members WHERE tid = ? ORDER BY role, apt_id, email", (tid,)).fetchall()


def member(conn: sqlite3.Connection, tid: str, email: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM members WHERE tid = ? AND email = ?", (tid, email.strip())).fetchone()
    if row is None:
        raise Invalid(_("אין משתמש {email}", email=email))
    return row


def elsewhere(conn: sqlite3.Connection, tid: str, email: str) -> bool:
    """Whether this login also belongs to another building, whose treasurer it is not ours to reset."""
    return conn.execute("SELECT 1 FROM members WHERE email = ? AND tid <> ?", (email, tid)).fetchone() is not None


def add_member(conn: sqlite3.Connection, tid: str, email: str, role: str, apt_id: int | None, now: datetime) -> str:
    email = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(email) > 254:
        raise Invalid(_("כתובת מייל לא תקינה: {email}", email=email))
    if role not in ROLES_HE:
        raise Invalid(_("תפקיד לא מוכר: {role}", role=role))
    if role != RESIDENT:
        apt_id = None
    elif apt_id is None:
        raise Invalid(_("לדייר צריך לבחור דירה"))
    if conn.execute("SELECT 1 FROM members WHERE tid = ? AND email = ?", (tid, email)).fetchone():
        raise Invalid(_("{email} כבר קיים. לסיסמה חדשה: \"סיסמה חדשה\" ברשימה.", email=email))
    conn.execute("INSERT INTO members (email, tid, role, apt_id, created_at) VALUES (?, ?, ?, ?, ?)",
                 (email, tid, role, apt_id, now.isoformat(timespec="seconds")))
    return email


def overview(conn: sqlite3.Connection) -> list[dict]:
    """Per building: its name and how many members of each role. Counts only."""
    rows = conn.execute("""
        SELECT t.id, t.name, t.created_at,
               SUM(m.role = 'treasurer') AS treasurers, SUM(m.role = 'viewer') AS viewers,
               SUM(m.role = 'resident') AS residents
        FROM tenants t LEFT JOIN members m ON m.tid = t.id GROUP BY t.id ORDER BY t.created_at
    """).fetchall()
    return [{**dict(r), **{k: r[k] or 0 for k in ("treasurers", "viewers", "residents")}} for r in rows]
