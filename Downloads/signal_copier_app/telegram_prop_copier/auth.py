"""Dashboard login, for running the copier on a server.

Off until a password is set (`python app.py --set-password`, or the COPIER_PASSWORD environment variable).
Once on, every page, API call and the live WebSocket need a session cookie from /login. The cookie is signed
with a random secret kept in settings.json, lasts 30 days, and is SameSite=Strict so other sites can't use it."""
from __future__ import annotations

import hashlib
import hmac
import html
import os
import secrets
import time
from http.cookies import SimpleCookie
from urllib.parse import parse_qs

COOKIE = "copier_session"
SESSION_SEC = 30 * 86400
LOCK_AFTER, LOCK_SEC = 8, 300           # failed logins per address before a 5-minute lockout
OPEN_PATHS = {"/login", "/logout", "/favicon.ico"}


def hash_password(pw: str, salt: str | None = None) -> dict:
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 300_000).hex()
    return {"salt": salt, "password_hash": h}


class Auth:
    def __init__(self, settings):
        self.settings = settings
        self.fails: dict[str, tuple[int, float]] = {}

    # ---------- config ----------
    @property
    def web(self) -> dict:
        w = self.settings.data.setdefault("web", {})
        if not w.get("secret"):
            w["secret"] = secrets.token_hex(32)
            self.settings.save()
        return w

    @property
    def enabled(self) -> bool:
        return bool(os.environ.get("COPIER_PASSWORD") or self.settings.data.get("web", {}).get("password_hash"))

    def set_password(self, pw: str):
        self.web.update(hash_password(pw))
        self.web["secret"] = secrets.token_hex(32)      # signs everyone out
        self.settings.save()

    def check_password(self, pw: str) -> bool:
        env = os.environ.get("COPIER_PASSWORD")
        if env:
            return hmac.compare_digest(pw.encode(), env.encode())
        w = self.web
        return bool(w.get("password_hash")) and hmac.compare_digest(hash_password(pw, w["salt"])["password_hash"], w["password_hash"])

    # ---------- sessions ----------
    def _sign(self, exp: int) -> str:
        return hmac.new(self.web["secret"].encode(), str(exp).encode(), hashlib.sha256).hexdigest()

    def new_session(self) -> str:
        exp = int(time.time()) + SESSION_SEC
        return f"{exp}.{self._sign(exp)}"

    def valid(self, token: str | None) -> bool:
        try:
            exp, sig = (token or "").split(".", 1)
            return int(exp) > time.time() and hmac.compare_digest(sig, self._sign(int(exp)))
        except ValueError:
            return False

    # ---------- ASGI middleware ----------
    def middleware(self, app):
        async def wrapped(scope, receive, send):
            if scope["type"] not in ("http", "websocket") or not self.enabled:
                return await app(scope, receive, send)
            path = scope.get("path", "")
            cookies = SimpleCookie()
            for k, v in scope.get("headers", []):
                if k == b"cookie":
                    cookies.load(v.decode("latin-1"))
            ok = self.valid(cookies[COOKIE].value if COOKIE in cookies else None)
            if scope["type"] == "websocket":
                if not ok:
                    return await send({"type": "websocket.close", "code": 1008})
                return await app(scope, receive, send)
            if path == "/login":
                return await self._login(scope, receive, send)
            if path == "/logout":
                return await self._reply(send, 303, b"", [(b"location", b"/login"),
                                                         (b"set-cookie", f"{COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict".encode())])
            if ok or path in OPEN_PATHS:
                return await app(scope, receive, send)
            if path.startswith("/api/"):
                return await self._reply(send, 401, b'{"detail":"not logged in"}', [(b"content-type", b"application/json")])
            return await self._reply(send, 303, b"", [(b"location", b"/login")])
        return wrapped

    @staticmethod
    async def _reply(send, status: int, body: bytes, headers: list):
        await send({"type": "http.response.start", "status": status,
                    "headers": headers + [(b"cache-control", b"no-store"), (b"x-frame-options", b"DENY")]})
        await send({"type": "http.response.body", "body": body})

    async def _login(self, scope, receive, send):
        ip = (scope.get("client") or ("?", 0))[0]
        for k, v in scope.get("headers", []):        # behind Caddy / a proxy: the real visitor address
            if k == b"x-forwarded-for":
                ip = v.decode().split(",")[0].strip()
        err = ""
        if scope["method"] == "POST":
            body = b""
            while True:
                m = await receive()
                body += m.get("body", b"")
                if not m.get("more_body") or len(body) > 10000:
                    break
            n, since = self.fails.get(ip, (0, 0.0))
            if n >= LOCK_AFTER and time.time() - since < LOCK_SEC:
                err = "Too many wrong passwords - wait 5 minutes."
            else:
                pw = (parse_qs(body.decode(errors="ignore")).get("password") or [""])[0]
                if self.check_password(pw):
                    self.fails.pop(ip, None)
                    https = any(k == b"x-forwarded-proto" and v == b"https" for k, v in scope.get("headers", [])) \
                        or scope.get("scheme") == "https"
                    cookie = f"{COOKIE}={self.new_session()}; Max-Age={SESSION_SEC}; Path=/; HttpOnly; SameSite=Strict" + ("; Secure" if https else "")
                    return await self._reply(send, 303, b"", [(b"location", b"/"), (b"set-cookie", cookie.encode())])
                import asyncio
                await asyncio.sleep(1)               # slow down guessing
                self.fails[ip] = (n + 1 if time.time() - since < LOCK_SEC else 1, time.time())
                err = "Wrong password."
        await self._reply(send, 200, LOGIN_PAGE.replace("{err}", html.escape(err)).encode(),
                          [(b"content-type", b"text/html; charset=utf-8")])


LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Signal Copier</title><style>
:root{--page:#f3f4f7;--surface:#fff;--ink:#12141a;--muted:#6b7280;--accent:#3767f0;--border:rgba(18,20,26,.14);--down:#d23f3f}
@media (prefers-color-scheme:dark){:root{--page:#0b0d12;--surface:#13161d;--ink:#e8eaf0;--muted:#8b93a3;--accent:#5b86ff;--border:rgba(255,255,255,.12);--down:#f0645f}}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--page);color:var(--ink);
font:15px "Segoe UI",system-ui,-apple-system,sans-serif;padding:16px}
form{width:100%;max-width:340px;background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:28px;display:grid;gap:14px}
h1{margin:0;font-size:20px}p{margin:0;color:var(--muted);font-size:13px}.err{color:var(--down)}
input{font:inherit;padding:10px 12px;border-radius:9px;border:1px solid var(--border);background:var(--page);color:var(--ink)}
button{font:inherit;font-weight:600;padding:10px;border:0;border-radius:9px;background:var(--accent);color:#fff;cursor:pointer}
</style></head><body><form method="post" action="/login"><h1>Signal Copier</h1><p>Enter the dashboard password.</p>
<input type="password" name="password" autocomplete="current-password" autofocus required aria-label="Password">
<p class="err">{err}</p><button type="submit">Log in</button></form></body></html>"""
