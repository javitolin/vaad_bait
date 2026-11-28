import asyncio
import hashlib
import hmac
import os
import tempfile
import time
import unittest

import auth

KEY = b"k" * 32


class SessionTest(unittest.TestCase):
    def test_round_trip(self):
        for role in (auth.TREASURER, auth.VIEWER):
            cookie = auth.sign_session("me@example.com", role, int(time.time()) + 60, KEY)
            self.assertEqual(auth.session_user(cookie, KEY), ("me@example.com", role))

    def test_rejects_forged_expired_and_missing(self):
        good = auth.sign_session("me@example.com", auth.VIEWER, int(time.time()) + 60, KEY)
        forged = good.replace("me@", "them@")
        promoted = good.replace(f"|{auth.VIEWER}|", f"|{auth.TREASURER}|")
        expired = auth.sign_session("me@example.com", auth.TREASURER, int(time.time()) - 1, KEY)
        unknown_role = auth.sign_session("me@example.com", "admin", int(time.time()) + 60, KEY)
        old_payload = f"me@example.com|{int(time.time()) + 60}"
        old_format = f"{old_payload}|{hmac.new(KEY, old_payload.encode(), hashlib.sha256).hexdigest()}"
        for cookie in (forged, promoted, expired, unknown_role, old_format, "", None, "garbage", good + "x"):
            with self.subTest(cookie):
                self.assertIsNone(auth.session_user(cookie, KEY))
        self.assertIsNone(auth.session_user(good, b"other-key" * 4))


class AccessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = cls.data.name
        os.environ.pop("DEV_USER", None)
        os.environ.pop("BUCKET", None)
        import main
        cls.main = main
        auth._hmac_key = KEY

    @classmethod
    def tearDownClass(cls):
        auth._hmac_key = None
        cls.data.cleanup()

    def status(self, method: str, path: str, role: str) -> int:
        cookie = auth.sign_session("someone@example.com", role, int(time.time()) + 60, KEY)
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "https",
            "method": method, "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": [(b"host", b"test"), (b"cookie", f"{auth.SESSION_COOKIE}={cookie}".encode())],
            "client": ("127.0.0.1", 1), "server": ("test", 443),
        }
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        asyncio.run(self.main.app(scope, receive, send))
        return sent[0]["status"]

    def test_viewer_cannot_post(self):
        self.assertEqual(self.status("POST", "/marks", auth.VIEWER), 403)
        # Gets past the gate and fails only on the empty form.
        self.assertEqual(self.status("POST", "/marks", auth.TREASURER), 400)

    def test_every_page_renders_for_both_roles(self):
        for role in (auth.VIEWER, auth.TREASURER):
            for path in ("/grid", "/todo", "/expenses", "/accounts", "/receipts", "/apartments", "/more"):
                with self.subTest(role=role, path=path):
                    self.assertEqual(self.status("GET", path, role), 200)


if __name__ == "__main__":
    unittest.main()
