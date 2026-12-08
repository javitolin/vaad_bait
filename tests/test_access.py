import asyncio
import os
import tempfile
import time
import unittest
from datetime import date, datetime
from unittest import mock
from urllib.parse import urlencode

import auth
import control
import db
import i18n
import ledger
from control import RESIDENT, TREASURER, VIEWER

KEY = b"k" * 32
NOW = datetime(2026, 3, 1, 10, 0)
ROOT = "root@example.com"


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
        cls.a, a = cls.building("Building A", "treasurer@example.com")
        cls.b, _ = cls.building("Building B", "other@example.com")
        with main.control_store().write() as conn:
            control.add_member(conn, cls.a, "viewer@example.com", VIEWER, None, NOW)
            control.add_member(conn, cls.a, "resident@example.com", RESIDENT, 3, NOW)
            for tid in (cls.a, cls.b):
                control.add_member(conn, tid, "multi@example.com", VIEWER, None, NOW)
        with a.write() as conn:
            paid = {"amount": 25000, "method": "transfer", "period": "2026-01", "paid_on": date(2026, 1, 5), "now": NOW}
            cls.mine = ledger.record_payment(conn, apt_id=3, **paid)
            cls.theirs = ledger.record_payment(conn, apt_id=5, **paid)

    @classmethod
    def building(cls, name: str, treasurer: str):
        tid = control.new_tid()
        _, wrapped = control.new_tenant_key(cls.main.master_key(), tid)
        with cls.main.control_store().write() as conn:
            control.add_tenant(conn, tid, name, wrapped, NOW)
            control.add_member(conn, tid, treasurer, TREASURER, None, NOW)
        store = cls.main.building_store(tid, wrapped)
        with store.write() as conn:
            db.save_settings(conn, {"building_name": name})
        return tid, store

    @classmethod
    def tearDownClass(cls):
        auth._hmac_key = None
        cls.data.cleanup()

    def call(self, method: str, path: str, who: str, form: dict | None = None, building: str = "",
             lang: str = "", upload: tuple[str, str, bytes] | None = None) -> tuple[int, str]:
        kind = auth.SUPERADMIN if who == ROOT else auth.MEMBER
        cookie = f"{auth.SESSION_COOKIE}={auth.sign_session(who, kind, int(time.time()) + 60, KEY)}"
        if building:
            cookie += f"; {self.main.BUILDING_COOKIE}={building}"
        if lang:
            cookie += f"; {i18n.COOKIE}={lang}"
        path, _, query = path.partition("?")
        body, content_type = urlencode(form or {}).encode(), b"application/x-www-form-urlencoded"
        if upload:
            # A multipart body with the form's fields and one file in `files`, as the page's JS sends it.
            name, file_type, data = upload
            body = b"".join(
                [f'--b\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in (form or {}).items()]
                + [f'--b\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\nContent-Type: {file_type}\r\n\r\n'.encode(),
                   data, b"\r\n--b--\r\n"])
            content_type = b"multipart/form-data; boundary=b"
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "https",
            "method": method, "path": path, "raw_path": path.encode(), "query_string": query.encode(), "root_path": "",
            "headers": [(b"host", b"test"), (b"cookie", cookie.encode()),
                        (b"content-type", content_type)],
            "client": ("127.0.0.1", 1), "server": ("test", 443),
        }
        sent = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)

        asyncio.run(self.main.app(scope, receive, send))
        self.headers = dict(sent[0]["headers"])
        return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:]).decode(errors="replace")

    def status(self, method: str, path: str, who: str, form: dict | None = None, building: str = "",
               lang: str = "", upload: tuple[str, str, bytes] | None = None) -> int:
        return self.call(method, path, who, form, building, lang, upload)[0]

    def test_policy(self):
        names = [r.name for r in self.main.app.routes if hasattr(r, "methods")]
        self.assertEqual(len(names), len(set(names)), "ACCESS is keyed by route name")
        self.assertLessEqual(set(self.main.ACCESS) | self.main.ADMIN | self.main.PUBLIC, set(names),
                             "a listed route does not exist")
        self.assertEqual(self.main.ADMIN & (set(self.main.ACCESS) | self.main.PUBLIC), set())
        allowed = lambda role: {n for n, roles in self.main.ACCESS.items() if role in roles}  # noqa: E731
        self.assertEqual(allowed(RESIDENT), {
            "more", "switch_building", "set_language", "receipt_pdf", "apartment_statement", "expenses_page", "expense_file",
            "summary_pdf", "my_apartment", "save_my_apartment",
        })
        changes = {r.name for r in self.main.app.routes if set(getattr(r, "methods", ())) - {"GET", "HEAD"}}
        self.assertEqual(allowed(VIEWER) & changes, {"switch_building", "set_language"})
        self.assertEqual(allowed(RESIDENT) & changes, {"switch_building", "set_language", "save_my_apartment"})
        self.assertEqual(self.main.ADMIN & changes, {"create_building"})
        self.assertEqual(self.main.PUBLIC & changes, set())

    def test_viewer_cannot_change_anything(self):
        self.assertEqual(self.status("POST", "/marks", "viewer@example.com"), 403)
        # Gets past the gate and fails only on the empty form.
        self.assertEqual(self.status("POST", "/marks", "treasurer@example.com"), 400)

    def test_inventory_is_the_treasurers_to_change_and_not_for_residents(self):
        t = "treasurer@example.com"
        self.assertEqual(self.status("GET", "/inventory", "resident@example.com"), 403)
        item = {"name": "Test key", "qty": "2", "kept_at": "drawer"}
        self.assertEqual(self.status("POST", "/inventory/items", "viewer@example.com", item), 403)
        self.assertEqual(self.status("POST", "/inventory/items", t, item), 303)
        self.assertEqual(self.status("POST", "/inventory/items", t, item), 400)
        self.assertIn("Test key", self.call("GET", "/inventory", "viewer@example.com")[1])
        with self.main._buildings[self.a].read() as conn:
            item_id = conn.execute("SELECT id FROM items").fetchone()[0]
        lend = {"holder": "Dana Test", "qty": "1", "day": "2026-03-01"}
        self.assertEqual(self.status("POST", f"/inventory/items/{item_id}/lend", "viewer@example.com", lend), 403)
        self.assertEqual(self.status("POST", f"/inventory/items/{item_id}/lend", t, lend), 303)
        for who in (t, "viewer@example.com"):
            status, page = self.call("GET", "/inventory", who, lang="en")
            self.assertEqual(status, 200)
            self.assertIn("Dana Test", page)
        self.assertEqual(self.status("POST", f"/inventory/items/{item_id}", "viewer@example.com", {**item, "qty": "3"}), 403)
        self.assertEqual(self.status("POST", f"/inventory/items/{item_id}", t, {**item, "qty": "3"}), 303)
        back = {"day": "2026-03-02"}
        self.assertEqual(self.status("POST", "/inventory/loans/1/return", "viewer@example.com", back), 403)
        self.assertEqual(self.status("POST", "/inventory/loans/1/return", t, back), 303)
        for who in (t, "viewer@example.com"):
            self.assertEqual(self.status("GET", "/inventory", who, lang="ru"), 200)
        # Another building never sees it.
        self.assertNotIn("Test key", self.call("GET", "/inventory", "other@example.com")[1])
        for path in ("/inventory/loans/1/delete", f"/inventory/items/{item_id}/delete"):
            self.assertEqual(self.status("POST", path, "viewer@example.com"), 403)
            self.assertEqual(self.status("POST", path, t), 303)

    def test_documents_are_the_treasurers_and_stay_in_their_building(self):
        t = "treasurer@example.com"
        for who in ("viewer@example.com", "resident@example.com"):
            self.assertEqual(self.status("GET", "/documents", who), 403)
            self.assertEqual(self.status("GET", "/documents/1/file", who), 403)
            self.assertEqual(self.status("POST", "/documents", who), 403)
            self.assertEqual(self.status("POST", "/documents/1/delete", who), 403)
        self.assertEqual(self.status("GET", "/documents", t), 200)
        pdf = b"%PDF-1.4 test document"
        form = {"category": "Test forms", "apt_id": "3", "title": "Signed form"}
        for upload, wanted in ((None, 400), (("a.html", "text/html", b"<b>x</b>"), 400),
                               (("a.pdf", "application/pdf", b"x" * (self.main.MAX_UPLOAD + 1)), 400),
                               (("a.pdf", "application/pdf", pdf), 303)):
            with self.subTest(upload and upload[0]):
                self.assertEqual(self.status("POST", "/documents", t, form, upload=upload), wanted)
        self.assertEqual(self.headers[b"location"], b"/documents?category=Test+forms")
        status, page = self.call("GET", "/documents?category=Test+forms&apt=3", t, lang="en")
        self.assertEqual(status, 200)
        for text in ("Signed form", "Apt 3 · "):
            self.assertIn(text, page)
        # The strip counts apartments in the category, whatever apartment is filtered; no category, no strip.
        for query in ("category=Test+forms", "category=Test+forms&apt=4"):
            self.assertIn("1 of 12 apartments have a document", self.call("GET", f"/documents?{query}", t, lang="en")[1])
        self.assertNotIn("apartments have a document", self.call("GET", "/documents", t, lang="en")[1])
        # An empty filter value, as the filter form sends for "all", is no filter.
        self.assertIn("Signed form", self.call("GET", "/documents?category=&apt=", t)[1])
        self.assertNotIn("Signed form", self.call("GET", "/documents?apt=4", t)[1])
        with self.main._buildings[self.a].read() as conn:
            doc_id = conn.execute("SELECT id FROM documents").fetchone()[0]
        status, body = self.call("GET", f"/documents/{doc_id}/file", t)
        self.assertEqual((status, body, self.headers[b"content-type"]), (200, pdf.decode(), b"application/pdf"))
        # Another building's treasurer neither sees the document nor opens it by id.
        other = "other@example.com"
        self.assertNotIn("Signed form", self.call("GET", "/documents", other)[1])
        self.assertEqual(self.status("GET", f"/documents/{doc_id}/file", other), 400)
        self.assertEqual(self.status("POST", f"/documents/{doc_id}/delete", t, {"back": "/documents?apt=3"}), 303)
        self.assertEqual(self.headers[b"location"], b"/documents?apt=3")
        self.assertEqual(self.status("GET", f"/documents/{doc_id}/file", t), 400)

    def test_unknown_login_gets_nothing(self):
        for path in ("/grid", "/me", "/expenses", "/admin"):
            with self.subTest(path):
                self.assertEqual(self.status("GET", path, "stranger@example.com"), 403)

    def test_buildings_are_separate(self):
        # The building cookie only chooses among the user's own buildings.
        self.assertIn("Building A", self.call("GET", "/settings", "treasurer@example.com", building=self.b)[1])
        self.assertNotIn("Building B", self.call("GET", "/settings", "treasurer@example.com", building=self.b)[1])
        self.assertIn("Building B", self.call("GET", "/settings", "other@example.com")[1])
        self.assertEqual(self.status("GET", f"/receipts/{self.mine}/pdf", "other@example.com"), 400)
        self.assertIn("Building B", self.call("GET", "/grid", "multi@example.com", building=self.b)[1])
        self.assertIn("Building A", self.call("GET", "/grid", "multi@example.com", building=self.a)[1])
        self.assertEqual(self.status("POST", "/building", "treasurer@example.com", {"tid": self.b}), 403)
        self.assertEqual(self.status("POST", "/building", "multi@example.com", {"tid": self.b}), 303)
        self.assertIn(f"{self.main.BUILDING_COOKIE}={self.b}".encode(), self.headers[b"set-cookie"])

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
        # A treasurer passes the route gate but has no apartment of their own.
        self.assertEqual(self.status("GET", "/me", "treasurer@example.com"), 302)
        self.assertEqual(self.status("POST", "/me", "treasurer@example.com", {"phone": "050-1111111"}), 403)
        with self.main._buildings[self.a].read() as conn:
            row = conn.execute("SELECT occupant, phone, monthly_fee FROM apartments WHERE id = 3").fetchone()
        self.assertEqual(tuple(row), ("Dana Test", "050-1234567", db.DEFAULT_FEE))

    def test_resident_summary_has_no_apartments(self):
        seen = []

        def capture(sm, *_args):
            seen.append(list(sm["apartments"]))
            return b"%PDF"

        with mock.patch.object(self.main.pdf, "summary_pdf", capture):
            self.assertEqual(self.status("GET", "/summary/2026/pdf", "resident@example.com"), 200)
            self.assertEqual(self.status("GET", "/summary/2026/pdf", "treasurer@example.com"), 200)
        self.assertEqual(seen[0], [])
        self.assertTrue(seen[1])

    def test_users_page(self):
        t = "treasurer@example.com"
        form = {"email": "New.Person@Example.com", "role": RESIDENT, "apt_id": "4"}
        self.assertEqual(self.status("POST", "/users", "viewer@example.com", form), 403)
        status, page = self.call("POST", "/users", t, form)
        self.assertEqual(status, 200)
        self.assertIn("new.person@example.com", page)
        self.assertEqual(self.status("POST", "/users", t, form), 400)
        self.assertEqual(self.status("GET", "/me", "new.person@example.com"), 200)
        # A viewer's invite goes to no apartment's phone, even though the form sends an apartment.
        status, page = self.call("POST", "/users", t, {"email": "guest@example.com", "role": VIEWER, "apt_id": "3"})
        self.assertIn('href="https://wa.me/?text=', page)
        self.assertEqual(self.status("POST", "/users/remove", t, {"email": form["email"]}), 200)
        self.assertEqual(self.status("GET", "/me", "new.person@example.com"), 403)
        self.assertEqual(self.status("POST", "/users/remove", t, {"email": t}), 400)

    def test_a_treasurer_cannot_take_over_a_login_from_another_building(self):
        t = "treasurer@example.com"
        with mock.patch.object(auth, "reset_login") as reset, mock.patch.object(auth, "disable_login") as disable, \
                mock.patch.object(auth, "create_login", return_value=None) as create:
            self.assertEqual(self.status("POST", "/users", t, {"email": "other@example.com", "role": VIEWER}), 200)
            create.assert_called_once_with("other@example.com", recover=False)
            self.assertEqual(self.status("POST", "/users/reset", t, {"email": "other@example.com"}), 400)
            self.assertEqual(self.status("POST", "/users/remove", t, {"email": "other@example.com"}), 200)
        reset.assert_not_called()
        disable.assert_not_called()
        self.assertIn("Building B", self.call("GET", "/settings", "other@example.com")[1])

    def test_superadmin_sees_counts_not_buildings(self):
        status, page = self.call("GET", "/admin", ROOT)
        self.assertEqual(status, 200)
        self.assertNotIn("treasurer@example.com", page)
        self.assertEqual(self.status("GET", "/grid", ROOT), 403)
        self.assertEqual(self.status("GET", "/admin", "treasurer@example.com"), 403)
        self.assertEqual(self.call("GET", "/", ROOT)[0], 302)
        self.assertEqual(self.headers[b"location"], b"/admin")
        form = {"name": "Building C", "apartments": "20", "email": "c@example.com"}
        self.assertEqual(self.status("POST", "/admin/buildings", "treasurer@example.com", form), 403)
        self.assertEqual(self.status("POST", "/admin/buildings", ROOT, form), 200)
        status, page = self.call("GET", "/apartments", "c@example.com")
        self.assertIn("Building C", page)
        self.assertIn("20 דירות", page)

    def test_every_page_renders(self):
        pages = {
            "treasurer@example.com": ("/grid", "/todo", "/expenses", "/expenses?view=months", "/accounts", "/receipts", "/apartments", "/inventory",
                                      "/documents", "/more", "/settings", "/users"),
            "viewer@example.com": ("/grid", "/todo", "/expenses", "/accounts", "/receipts", "/apartments", "/inventory", "/more"),
            "resident@example.com": ("/me", "/expenses", "/expenses?view=months", "/more"),
            ROOT: ("/admin",),
        }
        for lang in i18n.LANGUAGES:
            for who, paths in pages.items():
                for path in paths:
                    with self.subTest(lang=lang, who=who, path=path):
                        status, page = self.call("GET", path, who, lang=lang)
                        self.assertEqual(status, 200)
                        self.assertIn(f'<html lang="{lang}" dir="{"rtl" if lang == "he" else "ltr"}">', page)

    def test_language(self):
        for chosen, back, kept, goes in (("ru", "/me?year=2026", "ru", "/me?year=2026"), ("xx", "//elsewhere", "he", "/")):
            status, _ = self.call("POST", "/language", "resident@example.com", {"lang": chosen, "back": back})
            self.assertEqual((status, self.headers[b"location"].decode()), (303, goes))
            self.assertIn(f"{i18n.COOKIE}={kept};", self.headers[b"set-cookie"].decode())
        # An error raised deep in ledger arrives in the reader's language.
        status, page = self.call("GET", "/receipts/999999/pdf", "resident@example.com", lang="en")
        self.assertEqual(status, 400)
        self.assertIn("No receipt 999999", page)


if __name__ == "__main__":
    unittest.main()
