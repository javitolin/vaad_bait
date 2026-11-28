import asyncio
import os
import tempfile
import time
import unittest
from datetime import date, datetime
from unittest import mock
from urllib.parse import urlencode

import auth
import ledger

KEY = b"k" * 32
NOW = datetime(2026, 3, 1, 10, 0)


class AccessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = cls.data.name
        for name in ("DEV_USER", "BUCKET", "USER_POOL_ID"):
            os.environ.pop(name, None)
        import main
        cls.main = main
        auth._hmac_key = KEY
        with main.store.write() as conn:
            ledger.add_user(conn, "viewer@example.com", auth.VIEWER, None, NOW)
            ledger.add_user(conn, "resident@example.com", auth.RESIDENT, 3, NOW)
            paid = {"amount": 25000, "method": "transfer", "period": "2026-01", "paid_on": date(2026, 1, 5), "now": NOW}
            cls.mine = ledger.record_payment(conn, apt_id=3, **paid)
            cls.theirs = ledger.record_payment(conn, apt_id=5, **paid)

    @classmethod
    def tearDownClass(cls):
        auth._hmac_key = None
        cls.data.cleanup()

    def call(self, method: str, path: str, who: str, form: dict | None = None) -> tuple[int, str]:
        kind = auth.TREASURER if who == "treasurer@example.com" else auth.MEMBER
        cookie = auth.sign_session(who, kind, int(time.time()) + 60, KEY)
        path, _, query = path.partition("?")
        body = urlencode(form or {}).encode()
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "https",
            "method": method, "path": path, "raw_path": path.encode(), "query_string": query.encode(), "root_path": "",
            "headers": [(b"host", b"test"), (b"cookie", f"{auth.SESSION_COOKIE}={cookie}".encode()),
                        (b"content-type", b"application/x-www-form-urlencoded")],
            "client": ("127.0.0.1", 1), "server": ("test", 443),
        }
        sent = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)

        asyncio.run(self.main.app(scope, receive, send))
        return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:]).decode(errors="replace")

    def status(self, method: str, path: str, who: str, form: dict | None = None) -> int:
        return self.call(method, path, who, form)[0]

    def test_policy(self):
        names = [r.name for r in self.main.app.routes if hasattr(r, "methods")]
        self.assertEqual(len(names), len(set(names)), "ACCESS is keyed by route name")
        self.assertLessEqual(set(self.main.ACCESS), set(names), "ACCESS names a route that does not exist")
        allowed = lambda role: {n for n, roles in self.main.ACCESS.items() if role in roles}  # noqa: E731
        self.assertEqual(allowed(auth.RESIDENT), {
            "home", "more", "receipt_pdf", "apartment_statement", "expenses_page", "expense_file", "summary_pdf",
            "my_apartment", "save_my_apartment",
        })
        changes = {r.name for r in self.main.app.routes if set(getattr(r, "methods", ())) - {"GET", "HEAD"}}
        self.assertEqual(allowed(auth.VIEWER) & changes, set(), "a viewer can change nothing")
        self.assertEqual(allowed(auth.RESIDENT) & changes, {"save_my_apartment"})

    def test_viewer_cannot_change_anything(self):
        self.assertEqual(self.status("POST", "/marks", "viewer@example.com"), 403)
        # Gets past the gate and fails only on the empty form.
        self.assertEqual(self.status("POST", "/marks", "treasurer@example.com"), 400)

    def test_unknown_login_gets_nothing(self):
        for path in ("/grid", "/me", "/expenses"):
            with self.subTest(path):
                self.assertEqual(self.status("GET", path, "stranger@example.com"), 403)

    def test_resident_reaches_only_their_apartment(self):
        who = "resident@example.com"
        self.assertEqual(self.status("GET", "/grid", who), 403)
        self.assertEqual(self.status("GET", "/users", who), 403)
        self.assertEqual(self.status("GET", "/apartments/3/statement", who), 200)
        self.assertEqual(self.status("GET", f"/receipts/{self.mine}/pdf", who), 200)
        # Someone else's answers exactly like something that does not exist.
        for theirs, missing, message in (("/apartments/5/statement", "/apartments/99/statement", "אין דירה {}"),
                                         (f"/receipts/{self.theirs}/pdf", "/receipts/99999/pdf", "אין קבלה {}")):
            with self.subTest(theirs):
                (status, page), (status_missing, page_missing) = self.call("GET", theirs, who), self.call("GET", missing, who)
                self.assertEqual((status, status_missing), (400, 400))
                self.assertIn(message.format(theirs.split("/")[2]), page)
                self.assertIn(message.format(missing.split("/")[2]), page_missing)

    def test_resident_changes_only_their_contact_details(self):
        who = "resident@example.com"
        self.assertEqual(self.status("POST", "/me", who, {"occupant": "Dana Test", "phone": "050-1234567"}), 303)
        self.assertEqual(self.status("POST", "/me", who, {"occupant": "x", "phone": "call me"}), 400)
        self.assertEqual(self.status("POST", "/apartments", who, {"phone_5": "050-0000000"}), 403)
        with self.main.store.read() as conn:
            row = conn.execute("SELECT occupant, phone, monthly_fee FROM apartments WHERE id = 3").fetchone()
        self.assertEqual(tuple(row), ("Dana Test", "050-1234567", ledger.db.DEFAULT_FEE))

    def test_resident_summary_has_no_apartments(self):
        seen = {}

        def capture(sm, *_args):
            seen[len(seen)] = list(sm["apartments"])
            return b"%PDF"

        with mock.patch.object(self.main.pdf, "summary_pdf", capture):
            self.assertEqual(self.status("GET", "/summary/2026/pdf", "resident@example.com"), 200)
            self.assertEqual(self.status("GET", "/summary/2026/pdf", "treasurer@example.com"), 200)
        self.assertEqual(seen[0], [])
        self.assertTrue(seen[1])

    def test_users_page(self):
        form = {"email": "New.Person@Example.com", "role": auth.RESIDENT, "apt_id": "4"}
        self.assertEqual(self.status("POST", "/users", "viewer@example.com", form), 403)
        status, page = self.call("POST", "/users", "treasurer@example.com", form)
        self.assertEqual(status, 200)
        self.assertIn("new.person@example.com", page)
        self.assertEqual(self.status("POST", "/users", "treasurer@example.com", form), 400)
        self.assertEqual(self.status("GET", "/me", "new.person@example.com"), 200)
        # A viewer's invite goes to no apartment's phone, even though the form sends an apartment.
        status, page = self.call("POST", "/users", "treasurer@example.com",
                                 {"email": "guest@example.com", "role": auth.VIEWER, "apt_id": "3"})
        self.assertEqual(status, 200)
        self.assertIn('href="https://wa.me/?text=', page)
        self.assertEqual(self.status("POST", "/users/remove", "treasurer@example.com", {"email": form["email"]}), 200)
        self.assertEqual(self.status("GET", "/me", "new.person@example.com"), 403)

    def test_every_page_renders(self):
        pages = {
            "treasurer@example.com": ("/grid", "/todo", "/expenses", "/accounts", "/receipts", "/apartments", "/more",
                                      "/settings", "/users"),
            "viewer@example.com": ("/grid", "/todo", "/expenses", "/accounts", "/receipts", "/apartments", "/more"),
            "resident@example.com": ("/me", "/expenses", "/more"),
        }
        for who, paths in pages.items():
            for path in paths:
                with self.subTest(who=who, path=path):
                    self.assertEqual(self.status("GET", path, who), 200)


if __name__ == "__main__":
    unittest.main()
