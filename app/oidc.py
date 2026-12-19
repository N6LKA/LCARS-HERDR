"""Single sign-on with an OpenID Connect provider (written for Authentik, works with any standards-following one).

Authorization Code flow with PKCE. The browser is sent to the provider, comes back to /login/sso/callback with a one-time code, and
this server (not the browser) swaps the code for the person's identity over HTTPS. Who may sign in is decided here, not by the
provider alone: the provider must say the person is in LCARS_OIDC_GROUP.

 - It is off unless LCARS_OIDC_ISSUER, LCARS_OIDC_CLIENT_ID, LCARS_OIDC_CLIENT_SECRET and LCARS_OIDC_GROUP are all set. The group is
   required on purpose: every LCARS user gets a shell on this machine, so "anyone who can log in to the provider" is never the rule.
 - The local username/password/2FA login keeps working next to it.
 - Nothing the browser holds is trusted: the state is single use, tied to the browser that started the login by a cookie, and
   expires in ten minutes; the token exchange is checked against the PKCE verifier; the ID token's issuer, audience, expiry and
   nonce are checked; the identity is then read from the provider's userinfo endpoint over HTTPS.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

STATE_TTL = 600
DISCOVERY_TTL = 3600
HTTP_TIMEOUT = 8
# Cloudflare and similar services in front of a provider reject the default "Python-urllib" agent with a 403, so say who we are.
USER_AGENT = "LCARS-HERDR (+https://github.com/N6LKA/LCARS-HERDR)"
BIND_COOKIE = "lcars_sso"
_lock = threading.Lock()
_pending: dict[str, dict] = {}
_disc: dict = {"at": 0, "doc": None, "issuer": ""}


class SSOError(Exception):
    """Something went wrong signing in. The text is for the server log only; the browser is told nothing specific."""


class SSODenied(SSOError):
    """The provider vouched for the person, but they are not in the group that may use LCARS."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def issuer() -> str:
    return _env("LCARS_OIDC_ISSUER")


def enabled() -> bool:
    return bool(issuer() and _env("LCARS_OIDC_CLIENT_ID") and _env("LCARS_OIDC_CLIENT_SECRET") and _env("LCARS_OIDC_GROUP"))


def auto_redirect() -> bool:
    return enabled() and _env("LCARS_OIDC_AUTO", "0").lower() in ("1", "true", "yes", "on")


def label() -> str:
    return _env("LCARS_OIDC_LABEL") or "SIGN IN WITH AUTHENTIK"


def b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _https_or_local(url: str) -> bool:
    p = urllib.parse.urlparse(url)
    return p.scheme == "https" or (p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost", "::1"))


def _get(url: str, headers: dict | None = None) -> dict:
    if not _https_or_local(url):
        raise SSOError("refusing a non-HTTPS provider address")
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            return json.loads(r.read(1_000_000))
    except (urllib.error.URLError, ValueError, OSError) as e:
        raise SSOError(f"could not read {urllib.parse.urlparse(url).path}: {e}")


def _post(url: str, form: dict) -> dict:
    if not _https_or_local(url):
        raise SSOError("refusing a non-HTTPS provider address")
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), method="POST",
                                 headers={"Accept": "application/json", "User-Agent": USER_AGENT, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            return json.loads(r.read(1_000_000))
    except urllib.error.HTTPError as e:
        raise SSOError(f"the provider refused the token request ({e.code})")
    except (urllib.error.URLError, ValueError, OSError) as e:
        raise SSOError(f"token request failed: {e}")


def discovery() -> dict:
    """The provider's endpoints, read from its well-known document (cached for an hour)."""
    iss = issuer()
    with _lock:
        if _disc["doc"] and _disc["issuer"] == iss and time.time() - _disc["at"] < DISCOVERY_TTL:
            return _disc["doc"]
    doc = _get(iss.rstrip("/") + "/.well-known/openid-configuration")
    for k in ("issuer", "authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
        if not doc.get(k):
            raise SSOError(f"the provider's configuration has no {k}")
    for k in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
        if not _https_or_local(doc[k]):
            raise SSOError(f"the provider's {k} is not HTTPS")
    with _lock:
        _disc.update(at=time.time(), doc=doc, issuer=iss)
    return doc


def _prune(now: float) -> None:
    for k in [k for k, v in _pending.items() if v["exp"] < now]:
        del _pending[k]
    if len(_pending) > 500:
        for k in sorted(_pending, key=lambda k: _pending[k]["exp"])[:100]:
            del _pending[k]


def begin(redirect_uri: str) -> tuple[str, str]:
    """(URL to send the browser to, value for the browser-binding cookie)."""
    doc = discovery()
    state, nonce, verifier, bind = (secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48), secrets.token_urlsafe(24))
    now = time.time()
    with _lock:
        _prune(now)
        _pending[_h(state)] = {"nonce": nonce, "verifier": verifier, "bind": _h(bind), "redirect": redirect_uri, "exp": now + STATE_TTL}
    q = {
        "response_type": "code", "client_id": _env("LCARS_OIDC_CLIENT_ID"), "redirect_uri": redirect_uri,
        "scope": _env("LCARS_OIDC_SCOPES") or "openid profile email", "state": state, "nonce": nonce,
        "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
        "code_challenge_method": "S256",
    }
    return doc["authorization_endpoint"] + ("&" if "?" in doc["authorization_endpoint"] else "?") + urllib.parse.urlencode(q), bind


def _id_token_claims(tok: str) -> dict:
    # Received straight from the token endpoint over HTTPS (OpenID Connect Core 3.1.3.7), so the signature is not needed;
    # the claims are still checked below, and the identity itself is read from userinfo.
    try:
        return json.loads(b64d(tok.split(".")[1]))
    except (IndexError, ValueError):
        raise SSOError("the ID token could not be read")


def finish(code: str, state: str, bind_cookie: str) -> dict:
    """Check the return trip and give back the person's claims. Raises SSOError (or SSODenied)."""
    if not (code and state and bind_cookie):
        raise SSOError("missing code, state or browser cookie")
    with _lock:
        p = _pending.pop(_h(state), None)            # single use, whatever happens next
    if not p or p["exp"] < time.time():
        raise SSOError("unknown or expired login attempt")
    if not hmac.compare_digest(p["bind"], _h(bind_cookie)):
        raise SSOError("this browser did not start that login")
    doc = discovery()
    tok = _post(doc["token_endpoint"], {
        "grant_type": "authorization_code", "code": code, "redirect_uri": p["redirect"],
        "client_id": _env("LCARS_OIDC_CLIENT_ID"), "client_secret": _env("LCARS_OIDC_CLIENT_SECRET"), "code_verifier": p["verifier"],
    })
    idt, access = tok.get("id_token"), tok.get("access_token")
    if not idt or not access:
        raise SSOError("the token response had no ID token or access token")
    c = _id_token_claims(idt)
    aud = c.get("aud")
    aud = aud if isinstance(aud, list) else [aud]
    if c.get("iss") != doc["issuer"]:
        raise SSOError("the ID token is from a different issuer")
    if _env("LCARS_OIDC_CLIENT_ID") not in aud:
        raise SSOError("the ID token is for a different client")
    if float(c.get("exp", 0)) < time.time() - 60:
        raise SSOError("the ID token has expired")
    if not hmac.compare_digest(str(c.get("nonce", "")), p["nonce"]):
        raise SSOError("the ID token nonce does not match")
    info = _get(doc["userinfo_endpoint"], {"Authorization": "Bearer " + access})
    if not info.get("sub") or info.get("sub") != c.get("sub"):
        raise SSOError("userinfo is about a different person than the ID token")
    claims = {**c, **info}
    groups = claims.get("groups") or []
    if isinstance(groups, str):
        groups = [groups]
    if _env("LCARS_OIDC_GROUP") not in groups:
        raise SSODenied(f"{claims.get('preferred_username') or claims.get('sub')} is not in the group {_env('LCARS_OIDC_GROUP')}")
    return claims
