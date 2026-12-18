"""Single sign-on test. Runs a stand-in OpenID Connect provider and a throwaway LCARS (own accounts file, spare port), then checks
the happy path and the refusals. Touches nothing on this machine's real LCARS.   Run:  python3 scripts/oidc_test.py"""
import base64, hashlib, json, os, subprocess, sys, tempfile, threading, time, urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import httpx

ROOT = Path(__file__).resolve().parent.parent
IDP_PORT, APP_PORT = 17901, 17902
IDP, APP = f"http://127.0.0.1:{IDP_PORT}", f"http://127.0.0.1:{APP_PORT}"
GROUP, CLIENT, SECRET = "lcars-users", "lcars-test", "s3cret"
USERS = {  # name -> claims the stand-in provider will vouch for
    "larry": {"sub": "sub-larry", "preferred_username": "larry", "email": "l@example.test", "groups": [GROUP]},
    "monique": {"sub": "sub-monique", "preferred_username": "monique", "email": "m@example.test", "groups": [GROUP, "other"]},
    "mallory": {"sub": "sub-mallory", "preferred_username": "mallory", "email": "x@example.test", "groups": ["other"]},
    "larry2": {"sub": "sub-impostor", "preferred_username": "larry", "email": "i@example.test", "groups": [GROUP]},
}
mode = {"as": "larry", "aud": CLIENT, "nonce_bad": False, "iss": IDP + "/"}
codes: dict[str, dict] = {}


def b64(b): return base64.urlsafe_b64encode(b).decode().rstrip("=")


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, o, code=200):
        b = json.dumps(o).encode(); self.send_response(code); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urllib.parse.urlparse(self.path); q = dict(urllib.parse.parse_qsl(u.query))
        if u.path.endswith("/.well-known/openid-configuration"):
            return self._json({"issuer": IDP + "/", "authorization_endpoint": IDP + "/authorize", "token_endpoint": IDP + "/token", "userinfo_endpoint": IDP + "/userinfo"})
        if u.path == "/authorize":
            assert q["code_challenge_method"] == "S256" and q["response_type"] == "code" and q["client_id"] == CLIENT
            code = os.urandom(8).hex(); codes[code] = {"user": mode["as"], "nonce": q["nonce"], "challenge": q["code_challenge"], "redirect": q["redirect_uri"]}
            self.send_response(302); self.send_header("location", q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": q["state"]})); self.end_headers(); return
        if u.path == "/userinfo":
            tok = self.headers.get("authorization", "").removeprefix("Bearer ")
            who = tok.removeprefix("at-")
            return self._json(USERS[who]) if who in USERS else self._json({"error": "bad token"}, 401)
        self._json({}, 404)
    def do_POST(self):
        n = int(self.headers.get("content-length", 0)); f = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode()))
        c = codes.pop(f.get("code", ""), None)
        if not c or f.get("client_secret") != SECRET or f.get("redirect_uri") != c["redirect"]:
            return self._json({"error": "invalid_grant"}, 400)
        if b64(hashlib.sha256(f["code_verifier"].encode()).digest()) != c["challenge"]:
            return self._json({"error": "invalid_grant", "why": "pkce"}, 400)
        u = USERS[c["user"]]
        claims = {"iss": mode["iss"], "aud": mode["aud"], "sub": u["sub"], "exp": time.time() + 300, "nonce": "WRONG" if mode["nonce_bad"] else c["nonce"]}
        idt = ".".join([b64(b'{"alg":"none"}'), b64(json.dumps(claims).encode()), "sig"])
        self._json({"access_token": "at-" + c["user"], "id_token": idt, "token_type": "Bearer"})


results = []
def check(name, ok, extra=""):
    results.append(ok); print(("PASS " if ok else "FAIL ") + name + (f"  [{extra}]" if extra and not ok else ""))


def sso_flow(c: httpx.Client, skip_cookie=False, replay=False):
    """Walk /login/sso -> provider -> callback by hand. Returns the callback response."""
    r = c.get(APP + "/login/sso", follow_redirects=False)
    if r.status_code != 303: return r
    auth_url = r.headers["location"]
    r2 = httpx.get(auth_url, follow_redirects=False)            # the provider (a different site, no LCARS cookies)
    cb = r2.headers["location"]
    if skip_cookie: c.cookies.clear()
    r3 = c.get(cb, follow_redirects=False)
    if replay: return c.get(cb, follow_redirects=False)
    return r3


_n = [0]
def visitor():
    _n[0] += 1
    return httpx.Client(headers={"x-forwarded-for": f"10.9.0.{_n[0]}"})


def logged_in(c): return c.get(APP + "/api/status", follow_redirects=False).status_code == 200


def main():
    srv = HTTPServer(("127.0.0.1", IDP_PORT), Provider); threading.Thread(target=srv.serve_forever, daemon=True).start()
    tmp = tempfile.mkdtemp(); env = {**os.environ, "LCARS_AUTH_FILE": tmp + "/auth.json", "HOST": "127.0.0.1", "PORT": str(APP_PORT),
                                      "LCARS_OIDC_ISSUER": IDP + "/", "LCARS_OIDC_CLIENT_ID": CLIENT, "LCARS_OIDC_CLIENT_SECRET": SECRET,
                                      "LCARS_OIDC_GROUP": GROUP, "LCARS_OIDC_AUTO": "1", "LCARS_TRUSTED_PROXIES": "127.0.0.1"}
    env.pop("LCARS_TOKEN", None)
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(APP_PORT)], cwd=ROOT, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try: httpx.get(APP + "/login", timeout=1); break
            except Exception: time.sleep(.2)
        # a local account exists first (also proves the SSO button is hidden during first-run setup)
        c0 = httpx.Client()
        check("first run: no SSO offered while setting up", "sso" not in c0.get(APP + "/api/login/info").json())
        r = c0.post(APP + "/api/login/setup", json={"username": "larry", "password": "a-long-local-password"})
        check("first local account created", r.status_code == 200, r.text)
        info = httpx.get(APP + "/api/login/info").json()
        check("login info offers SSO with auto-redirect", info.get("sso", {}).get("auto") is True and "sso" in info, str(info))

        # 1 happy path, links to the existing local account
        mode["as"] = "larry"; c = visitor(); r = sso_flow(c)
        check("SSO login returns a page (not a redirect) and sets the session", r.status_code == 200 and "lcars_session" in c.cookies, f"{r.status_code}")
        check("session works", logged_in(c))
        users = json.loads(Path(tmp, "auth.json").read_text())["users"]
        check("linked to the existing 'larry' account", users["larry"].get("oidc_sub") == "sub-larry" and users["larry"].get("role") == "admin")
        # 2 new person in the group -> new account, role user, unusable password
        mode["as"] = "monique"; c = visitor(); sso_flow(c)
        users = json.loads(Path(tmp, "auth.json").read_text())["users"]
        check("new group member gets a normal user account", logged_in(c) and users.get("monique", {}).get("role") == "user")
        check("SSO-only account cannot use a password", httpx.post(APP + "/api/login", json={"username": "monique", "token": ""}, headers={"x-forwarded-for": "10.9.1.1"}).status_code == 401)
        # 3 not in the group
        mode["as"] = "mallory"; c = visitor(); r = sso_flow(c)
        check("user outside the group is refused", r.status_code == 303 and "sso=denied" in r.headers["location"] and not logged_in(c), r.headers.get("location", ""))
        check("no account created for them", "mallory" not in json.loads(Path(tmp, "auth.json").read_text())["users"])
        # 4 someone else claims an already-linked username
        mode["as"] = "larry2"; c = visitor(); r = sso_flow(c)
        check("a different identity cannot take over a linked username", not logged_in(c) and "sso=failed" in r.headers.get("location", ""), r.headers.get("location", ""))
        # 5 replay and wrong browser
        mode["as"] = "larry"; c = visitor(); r = sso_flow(c, replay=True)
        check("replaying a callback is refused", r.status_code == 303 and "sso=failed" in r.headers["location"])
        c = visitor(); r = sso_flow(c, skip_cookie=True)
        check("callback from a browser that did not start the login is refused", r.status_code == 303 and not logged_in(c))
        # 6 token checks
        mode["nonce_bad"] = True; c = visitor(); r = sso_flow(c); mode["nonce_bad"] = False
        check("wrong nonce is refused", not logged_in(c))
        mode["aud"] = "someone-else"; c = visitor(); r = sso_flow(c); mode["aud"] = CLIENT
        check("wrong audience is refused", not logged_in(c))
        mode["iss"] = "https://evil.example/"; c = visitor(); r = sso_flow(c); mode["iss"] = IDP + "/"
        check("wrong issuer is refused", not logged_in(c))
        # 7 the provider returning an error, and a forged state
        c = visitor(); r = c.get(APP + "/login/sso/callback?error=access_denied", follow_redirects=False)
        check("provider error is handled", r.status_code == 303 and not logged_in(c))
        r = c.get(APP + "/login/sso/callback?code=x&state=forged", follow_redirects=False)
        check("forged state is refused", r.status_code == 303 and not logged_in(c))
        # 7b the real login page in a real browser (auto-redirect, ?local=1 and ?signedout=1 stay on the page), if Playwright is around
        pw = "/opt/lcars-herdr/.devtools/node_modules/playwright"
        if Path(pw).exists():
            mode["as"] = "larry"
            js = """const {chromium}=require(process.argv[1]);(async()=>{const b=await chromium.launch();const out={};
for(const [k,u] of [['auto','/login'],['local','/login?local=1'],['signedout','/login?signedout=1'],['denied','/login?sso=denied&local=1']]){
 const x=await b.newContext();const p=await x.newPage();await p.goto(process.argv[2]+u,{waitUntil:'networkidle'}).catch(()=>{});await p.waitForTimeout(800);
 out[k]={url:p.url().replace(process.argv[2],''),btn:await p.evaluate(()=>{const e=document.getElementById('sso');return e&&!e.hidden?e.textContent:null}),form:await p.evaluate(()=>!(document.getElementById('f1')||{hidden:true}).hidden),link:await p.evaluate(()=>!(document.getElementById('lo')||{hidden:true}).hidden),msg:await p.evaluate(()=>(document.getElementById('m')||{}).textContent),cookie:(await x.cookies()).some(c=>c.name=='lcars_session')};await x.close()}
console.log(JSON.stringify(out));await b.close()})()"""
            o = json.loads(subprocess.run(["node", "-e", js, pw, APP], capture_output=True, text=True, timeout=90).stdout.strip().splitlines()[-1])
            check("browser: /login goes straight through SSO and lands signed in", o["auto"]["url"] in ("/", "/?") and o["auto"]["cookie"], str(o["auto"]))
            check("browser: /login?local=1 stays on the login page and shows the SSO button", o["local"]["url"].startswith("/login") and bool(o["local"]["btn"]), str(o["local"]))
            check("browser: /login?signedout=1 does not bounce straight back in", o["signedout"]["url"].startswith("/login") and not o["signedout"]["cookie"], str(o["signedout"]))
            check("browser: after sign-out the SSO button leads and the local form is tucked behind a link", o["signedout"]["form"] is False and o["signedout"]["link"] is True and bool(o["signedout"]["btn"]), str(o["signedout"]))
            check("browser: /login?local=1 shows the local form directly", o["local"]["form"] is True and o["local"]["link"] is False, str(o["local"]))
            check("browser: a refusal shows a message", "not allowed" in (o["denied"]["msg"] or ""), str(o["denied"]))
        # 7c failed local logins from one address must not block single sign-on
        bad = httpx.Client(headers={"x-forwarded-for": "10.9.7.7"})
        codes = [bad.post(APP + "/api/login", json={"username": "larry", "token": "wrong-%d" % i}).status_code for i in range(8)]
        check("repeated failed local logins get locked out", 429 in codes, str(codes))
        mode["as"] = "larry"; r = sso_flow(bad)
        check("...but single sign-on still works from that address", r.status_code == 200 and logged_in(bad), str(r.status_code))
        # 8 the local login still works and the callback path needs no session
        r = httpx.post(APP + "/api/login", json={"username": "larry", "token": "a-long-local-password"}, headers={"x-forwarded-for": "10.9.1.2"})
        check("local password login still works", r.status_code == 200)
        check("protected API still needs a session", httpx.get(APP + "/api/status", follow_redirects=False).status_code == 401)
    finally:
        p.terminate(); srv.shutdown()
    # 9 off by default
    env2 = {k: v for k, v in env.items() if not k.startswith("LCARS_OIDC")}; env2["PORT"] = str(APP_PORT + 1)
    p2 = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(APP_PORT + 1)], cwd=ROOT, env=env2,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try: httpx.get(f"http://127.0.0.1:{APP_PORT + 1}/login", timeout=1); break
            except Exception: time.sleep(.2)
        b = f"http://127.0.0.1:{APP_PORT + 1}"
        check("without settings, /login/sso is not there", httpx.get(b + "/login/sso", follow_redirects=False).status_code in (401, 404))
        check("without settings, login info has no SSO", "sso" not in httpx.get(b + "/api/login/info").json())
    finally:
        p2.terminate()
    print(f"\n{sum(results)}/{len(results)} passed"); sys.exit(0 if all(results) else 1)


main()
