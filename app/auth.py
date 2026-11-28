"""Cognito managed login with PKCE, ported from aws_gallery's auth Lambda.

Unlike the gallery there are no CloudFront signed cookies: every page is
rendered by this app, so the HMAC-signed session cookie is checked here.
"""
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import boto3
import jwt
from starlette.responses import HTMLResponse, RedirectResponse

import i18n
from i18n import _
from ledger import Invalid

COGNITO_DOMAIN = os.environ.get("COGNITO_DOMAIN", "")
CLIENT_ID = os.environ.get("CLIENT_ID", "")
USER_POOL_ID = os.environ.get("USER_POOL_ID", "")
REGION = os.environ.get("REGION", "us-east-1")
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")
HMAC_PARAM = os.environ.get("HMAC_PARAM", "")
SESSION_TTL = int(os.environ.get("SESSION_TTL", "604800"))

ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{USER_POOL_ID}"
REDIRECT_URI = f"{SITE_URL}/auth/callback"
SESSION_COOKIE = "vaad_user"

# Members of this Cognito group run the service (the /admin page). What anyone
# may do inside a building comes from their membership there, on each request.
SUPERADMIN = "superadmin"
MEMBER = "member"

_jwks_client = None
_hmac_key = None


def _secret() -> bytes:
    global _hmac_key
    if _hmac_key is None:
        _hmac_key = boto3.client("ssm").get_parameter(
            Name=HMAC_PARAM, WithDecryption=True
        )["Parameter"]["Value"].encode()
    return _hmac_key


def sign_session(email: str, role: str, expires: int, key: bytes | None = None) -> str:
    payload = f"{email}|{role}|{expires}"
    digest = hmac.new(key or _secret(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}|{digest}"


def session_user(cookie: str | None, key: bytes | None = None) -> tuple[str, str] | None:
    """(email, role) of the signed-in user, or None for a missing, forged or expired cookie."""
    if not cookie:
        return None
    payload, _, digest = cookie.rpartition("|")
    rest, _, expires = payload.rpartition("|")
    email, _, role = rest.rpartition("|")
    expected = hmac.new(key or _secret(), payload.encode(), hashlib.sha256).hexdigest()
    if not email or role not in (SUPERADMIN, MEMBER) or not hmac.compare_digest(digest, expected):
        return None
    if not expires.isdigit() or int(expires) < time.time():
        return None
    return email, role


def _jwks() -> jwt.PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks.json")
    return _jwks_client


def _set(response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(name, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="lax")


def _error(code: int, message: str) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><meta charset=utf-8><title>{_('בעיה בכניסה')}</title>"
        f"<body dir={'rtl' if i18n.current.get() == 'he' else 'ltr'} style='font-family:system-ui;padding:2rem'>"
        f"<h1>{_('בעיה בכניסה')}</h1><p>{html.escape(message)}</p><p><a href='/auth/login'>{_('לנסות שוב')}</a></p>",
        status_code=code,
        headers={"cache-control": "no-store"},
    )


def login(next_path: str) -> RedirectResponse:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24)
    if not next_path.startswith("/") or next_path.startswith("//"):
        next_path = "/"
    params = urllib.parse.urlencode({
        "client_id": CLIENT_ID,
        "response_type": "code",
        "scope": "openid email profile",
        "redirect_uri": REDIRECT_URI,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    response = RedirectResponse(f"https://{COGNITO_DOMAIN}/oauth2/authorize?{params}", 302,
                                headers={"cache-control": "no-store"})
    _set(response, "pkce", verifier, 600)
    _set(response, "state", state, 600)
    _set(response, "next", urllib.parse.quote(next_path), 600)
    return response


def callback(query: dict, cookies: dict):
    if "error" in query:
        return _error(400, f"Cognito: {query.get('error_description', query['error'])}")
    if not query.get("code"):
        return _error(400, _("לא התקבל קוד כניסה."))
    if not cookies.get("state") or not secrets.compare_digest(cookies["state"], query.get("state", "")):
        return _error(400, _("הכניסה לא הושלמה בדפדפן הזה."))
    if not cookies.get("pkce"):
        return _error(400, _("הכניסה לקחה יותר מדי זמן. התחל מחדש."))

    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "client_id": CLIENT_ID,
        "code": query["code"],
        "redirect_uri": REDIRECT_URI,
        "code_verifier": cookies["pkce"],
    }).encode()
    request = urllib.request.Request(
        f"https://{COGNITO_DOMAIN}/oauth2/token", data=body,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            tokens = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return _error(502, f"Token exchange failed: {exc.read().decode()[:200]}")

    # Back-channel TLS already authenticates the issuer; verifying anyway so a
    # misrouted or replayed token cannot mint a session.
    try:
        claims = jwt.decode(
            tokens["id_token"],
            _jwks().get_signing_key_from_jwt(tokens["id_token"]).key,
            algorithms=["RS256"],
            audience=CLIENT_ID,
            issuer=ISSUER,
        )
    except jwt.PyJWTError as exc:
        return _error(401, f"Token rejected: {exc}")

    role = SUPERADMIN if SUPERADMIN in claims.get("cognito:groups", []) else MEMBER
    expires = int(time.time()) + SESSION_TTL
    email = claims.get("email") or claims.get("cognito:username") or "unknown"
    next_path = urllib.parse.unquote(cookies.get("next", "/"))
    if not next_path.startswith("/") or next_path.startswith("//"):
        next_path = "/"
    response = RedirectResponse(next_path, 302, headers={"cache-control": "no-store"})
    _set(response, SESSION_COOKIE, sign_session(email, role, expires), SESSION_TTL)
    for stale in ("pkce", "state", "next"):
        _set(response, stale, "", 0)
    return response


def logout() -> RedirectResponse:
    params = urllib.parse.urlencode({"client_id": CLIENT_ID, "logout_uri": f"{SITE_URL}/"})
    response = RedirectResponse(f"https://{COGNITO_DOMAIN}/logout?{params}", 302,
                                headers={"cache-control": "no-store"})
    _set(response, SESSION_COOKIE, "", 0)
    return response


# --- logins treasurers hand out --------------------------------------------------
# The Lambda may create, enable, disable and reset logins, but not add anyone to
# the superadmin group, and it refuses to touch a superadmin's login: a bug here
# can never mint or take over the service's admin. Callers also refuse a login
# that belongs to another building (control.elsewhere).

def _idp():
    return boto3.client("cognito-idp", region_name=REGION)


def _one_time_password() -> str:
    # The pool wants upper, lower and a digit; the prefix guarantees all three.
    alphabet = string.ascii_letters + string.digits
    return f"Vaad{secrets.randbelow(10)}-" + "".join(secrets.choice(alphabet) for _ in range(12))


# How long a login made by an earlier attempt at the same add still counts as new:
# a retry whose first reply was lost, or the form sent again after a timeout.
FRESH_LOGIN = timedelta(minutes=10)


def _is_superadmin(idp, email: str) -> bool:
    groups = idp.admin_list_groups_for_user(UserPoolId=USER_POOL_ID, Username=email)["Groups"]
    return any(g["GroupName"] == SUPERADMIN for g in groups)


def _refuse_superadmin(idp, email: str) -> None:
    if _is_superadmin(idp, email):
        raise Invalid(_("את הכניסה של {email} מנהלים מהטרמינל.", email=email))


def _just_made(idp, email: str) -> bool:
    """Created moments ago and never signed into: its first one-time password was
    never shown, so nobody holds it."""
    user = idp.admin_get_user(UserPoolId=USER_POOL_ID, Username=email)
    return (user["UserStatus"] == "FORCE_CHANGE_PASSWORD" and user["Enabled"]
            and datetime.now(timezone.utc) - user["UserCreateDate"] < FRESH_LOGIN
            and not _is_superadmin(idp, email))


def create_login(email: str, recover: bool) -> str | None:
    """A new login with a one-time password to hand over, or None if the email
    already has one: an existing login is never changed by being added somewhere.

    The exception is a login an earlier attempt just made (see _just_made), which
    gets a fresh one-time password instead of being stranded. Callers pass
    recover=False when the email belongs to another building, whose new login is
    not this building's to take."""
    password = _one_time_password()
    if not USER_POOL_ID:  # make dev: there is no Cognito
        return password
    idp = _idp()
    try:
        idp.admin_create_user(
            UserPoolId=USER_POOL_ID, Username=email, TemporaryPassword=password, MessageAction="SUPPRESS",
            UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}],
        )
    except idp.exceptions.UsernameExistsException:
        if not (recover and _just_made(idp, email)):
            return None
        idp.admin_set_user_password(UserPoolId=USER_POOL_ID, Username=email, Password=password, Permanent=False)
    return password


def reset_login(email: str) -> str:
    """Re-enables the login with a new one-time password."""
    password = _one_time_password()
    if not USER_POOL_ID:
        return password
    idp = _idp()
    _refuse_superadmin(idp, email)
    idp.admin_enable_user(UserPoolId=USER_POOL_ID, Username=email)
    idp.admin_set_user_password(UserPoolId=USER_POOL_ID, Username=email, Password=password, Permanent=False)
    return password


def disable_login(email: str) -> None:
    if not USER_POOL_ID:
        return
    idp = _idp()
    try:
        _refuse_superadmin(idp, email)
        idp.admin_disable_user(UserPoolId=USER_POOL_ID, Username=email)
    except idp.exceptions.UserNotFoundException:
        pass
