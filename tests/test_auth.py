import hashlib
import hmac
import time
import unittest

import auth

KEY = b"k" * 32


class SessionTest(unittest.TestCase):
    def test_round_trip(self):
        for role in (auth.SUPERADMIN, auth.MEMBER):
            cookie = auth.sign_session("me@example.com", role, int(time.time()) + 60, KEY)
            self.assertEqual(auth.session_user(cookie, KEY), ("me@example.com", role))

    def test_rejects_forged_expired_and_missing(self):
        good = auth.sign_session("me@example.com", auth.MEMBER, int(time.time()) + 60, KEY)
        forged = good.replace("me@", "them@")
        promoted = good.replace(f"|{auth.MEMBER}|", f"|{auth.SUPERADMIN}|")
        expired = auth.sign_session("me@example.com", auth.SUPERADMIN, int(time.time()) - 1, KEY)
        unknown_role = auth.sign_session("me@example.com", "treasurer", int(time.time()) + 60, KEY)
        old_payload = f"me@example.com|{int(time.time()) + 60}"
        old_format = f"{old_payload}|{hmac.new(KEY, old_payload.encode(), hashlib.sha256).hexdigest()}"
        for cookie in (forged, promoted, expired, unknown_role, old_format, "", None, "garbage", good + "x"):
            with self.subTest(cookie):
                self.assertIsNone(auth.session_user(cookie, KEY))
        self.assertIsNone(auth.session_user(good, b"other-key" * 4))


if __name__ == "__main__":
    unittest.main()
