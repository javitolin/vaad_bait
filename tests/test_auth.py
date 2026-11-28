import hashlib
import hmac
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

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



class FakeIdp:
    """Just enough of Cognito's admin API."""

    class exceptions:
        UsernameExistsException = type("UsernameExistsException", (Exception,), {})
        UserNotFoundException = type("UserNotFoundException", (Exception,), {})

    def __init__(self):
        self.users, self.groups, self.passwords = {}, {}, {}

    def admin_create_user(self, UserPoolId, Username, TemporaryPassword, **_):
        if Username in self.users:
            raise self.exceptions.UsernameExistsException()
        self.add(Username)
        self.passwords[Username] = TemporaryPassword

    def add(self, email, status="FORCE_CHANGE_PASSWORD", age=timedelta(0), enabled=True, groups=()):
        self.users[email] = {"UserStatus": status, "Enabled": enabled, "UserCreateDate": datetime.now(timezone.utc) - age}
        self.groups[email] = list(groups)

    def admin_get_user(self, UserPoolId, Username):
        return self.users[Username]

    def admin_list_groups_for_user(self, UserPoolId, Username):
        return {"Groups": [{"GroupName": g} for g in self.groups[Username]]}

    def admin_set_user_password(self, UserPoolId, Username, Password, Permanent):
        self.passwords[Username] = Password


class CreateLoginTest(unittest.TestCase):
    def setUp(self):
        self.idp = FakeIdp()
        patches = (mock.patch.object(auth, "USER_POOL_ID", "pool"), mock.patch.object(auth, "_idp", lambda: self.idp))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_a_new_email_gets_a_login(self):
        password = auth.create_login("new@example.com", recover=True)
        self.assertEqual(self.idp.passwords["new@example.com"], password)

    def test_a_login_just_made_by_an_earlier_attempt_gets_a_fresh_password(self):
        self.idp.add("retry@example.com", age=timedelta(minutes=2))
        password = auth.create_login("retry@example.com", recover=True)
        self.assertIsNotNone(password)
        self.assertEqual(self.idp.passwords["retry@example.com"], password)

    def test_any_other_existing_login_is_left_alone(self):
        cases = {
            "old@example.com": {"age": auth.FRESH_LOGIN + timedelta(minutes=1)},
            "used@example.com": {"status": "CONFIRMED"},
            "off@example.com": {"enabled": False},
            "root@example.com": {"groups": [auth.SUPERADMIN]},
            "elsewhere@example.com": {},
        }
        for email, kwargs in cases.items():
            self.idp.add(email, **kwargs)
            with self.subTest(email):
                self.assertIsNone(auth.create_login(email, recover=email != "elsewhere@example.com"))
                self.assertNotIn(email, self.idp.passwords)


if __name__ == "__main__":
    unittest.main()
