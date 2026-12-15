"""Omnarr web app: one search across every media app on the server.

Run: uvicorn app.main:app --host 0.0.0.0 --port 8765
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, closing
from datetime import datetime
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import accounts, bookbridge_sync, config as config_mod, identity, indexer, live, normalize, notify, play, playstate, requests_, search, wanted
from .connectors import abs as abs_c, arr, calibre, jellyfin, komga, registry, romm, stash

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("omnarr")

cfg = config_mod.load()
INDEX = cfg.get("index.path", "/data/index.db")
STATE = cfg.get("index.state", "/data/state.db")
STATIC = os.path.join(os.path.dirname(__file__), "static")
from . import adultfind, adulttidy, autoalign, counterparts, devices, extend, provision, screenready, stalls, tailnet, watching  # noqa: E402
# Plug-ins: *.py files in /data/plugins (or OMNARR_PLUGINS). See docs/extending.md.
extend.load_plugins(os.environ.get("OMNARR_PLUGINS") or os.path.join(os.path.dirname(STATE) or ".", "plugins"))
SESSION_DAYS = 90
COOKIE = "omnarr_session"
# Served under a path prefix? Reverse proxies: set OMNARR_BASE_PATH (e.g. /omnarr) and strip it
# before forwarding. Home Assistant add-on: OMNARR_HA_INGRESS=1 — the prefix comes from the
# X-Ingress-Path header, and HA's own login is trusted, but ONLY for requests from HA's ingress proxy.
BASE_PATH = os.environ.get("OMNARR_BASE_PATH", "").rstrip("/")
HA_INGRESS = os.environ.get("OMNARR_HA_INGRESS") == "1"
NO_PW_HA = "No password is set for direct sign-in yet. Open Omnarr from Home Assistant and set one in Settings → Password."
INGRESS_PROXY = os.environ.get("OMNARR_INGRESS_PROXY", "172.30.32.2")

@asynccontextmanager
async def _lifespan(_app):
    _startup()                      # defined at the bottom: starts the indexer + wanted loops
    yield


app = FastAPI(title="Omnarr", docs_url=None, redoc_url=None, lifespan=_lifespan)
_index_lock = threading.Lock()
_index_ready = threading.Event()


# ── state DB, accounts and sessions ──────────────────────────────────────────
_accounts_ready = False


def state():
    global _accounts_ready
    con = indexer._state(STATE)
    con.row_factory = sqlite3.Row
    if not _accounts_ready:
        cfg.connections(fresh=True)           # makes sure the connections table exists
        accounts.ensure(con)                  # one-time import of the old single password
        _accounts_ready = True
    return con


_hash = accounts.hash_secret


def _setting(con, k):
    r = con.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r[0] if r else None


def _ingress_path(request):
    """HA ingress prefix when the request really came through HA's ingress proxy, else None."""
    if HA_INGRESS and request.client and request.client.host == INGRESS_PROXY:
        return request.headers.get("x-ingress-path") or None
    return None


def _base_path(request):
    return (_ingress_path(request) or BASE_PATH).rstrip("/")


def _session(request):
    """The current session joined with its account ({..., "account": {...}}), or None."""
    con = state()
    try:
        if _ingress_path(request):
            # HA has already authenticated this person: one account per HA user.
            uid = request.headers.get("x-remote-user-id") or "user"
            name = request.headers.get("x-remote-user-display-name") or request.headers.get("x-remote-user-name") or "ha-user"
            acct = accounts.for_ha_user(con, uid, name)
            tok = "ha:" + uid
            r = con.execute("SELECT * FROM sessions WHERE token=?", (tok,)).fetchone()
            if not r or r["account_id"] != acct["id"]:
                with con:
                    con.execute("INSERT OR REPLACE INTO sessions (token, created, expires, adult_until, account_id) "
                                "VALUES (?,?,?,?,?)", (tok, time.time(), 4102444800, (r["adult_until"] if r else 0) or 0, acct["id"]))
                r = con.execute("SELECT * FROM sessions WHERE token=?", (tok,)).fetchone()
        else:
            tok = request.cookies.get(COOKIE)
            if not tok or tok.startswith("ha:"):
                return None
            r = con.execute("SELECT * FROM sessions WHERE token=? AND expires>?", (tok, time.time())).fetchone()
            acct = accounts.get(con, r["account_id"]) if r else None
            if not acct:
                return None
        return {**dict(r), "account": dict(acct)}
    finally:
        con.close()


def _account(request):
    sess = _session(request)
    return sess["account"] if sess else None


def _adult_ok(sess):
    return (_adult_enabled() and bool(sess) and bool(sess["account"].get("adult_allowed"))
            and (sess.get("adult_until") or 0) > time.time())


ADMIN_PATHS = ("/api/setup/", "/api/reindex", "/api/override", "/api/accounts")
# Anything that makes the server fetch or change something needs the "can request" switch.
REQUEST_PATHS = ("/api/request/", "/api/action", "/api/wanted")
DOWNLOAD_PATHS = ("/api/download/",)
UPLOAD_PATHS = ("/api/upload",)
QUEUEABLE = ("/api/request/screen", "/api/request/game", "/api/request/book/download")


def _queueable(path, method):
    return method == "POST" and (path in QUEUEABLE or path == "/api/wanted")


@app.middleware("http")
async def revalidate_ui(request: Request, call_next):
    """The UI (html/js/css) must be re-checked on every load, or browsers keep running an old
    version after an upgrade. Unchanged files still come back as a cheap 304."""
    response = await call_next(request)
    if not request.url.path.startswith("/api/") and "cache-control" not in response.headers:
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and not path.startswith("/api/auth/") and path != "/api/health":
        sess = _session(request)
        if not sess:
            return JSONResponse({"error": "login required"}, status_code=401)
        if path.startswith(ADMIN_PATHS) and sess["account"]["role"] != "admin":
            return JSONResponse({"error": "Only an admin can do that", "detail": "Only an admin can do that"}, status_code=403)
        if (path.startswith(REQUEST_PATHS) and request.method != "GET"
                and not accounts.allowed(sess["account"], "can_request")
                and not (accounts.allowed(sess["account"], "can_ask") and _queueable(path, request.method))):
            msg = "Your account can browse and play, but not request downloads"
            return JSONResponse({"error": msg, "detail": msg}, status_code=403)
        if path.startswith(DOWNLOAD_PATHS) and not accounts.allowed(sess["account"], "can_download"):
            msg = "Your account can't save files to your device"
            return JSONResponse({"error": msg, "detail": msg}, status_code=403)
        if path.startswith(UPLOAD_PATHS) and request.method != "GET" and not accounts.allowed(sess["account"], "can_upload"):
            msg = "Your account can't upload files"
            return JSONResponse({"error": msg, "detail": msg}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def act_as(request: Request, call_next):
    """Jellyfin/ABS calls in this request use the signed-in person's own identity."""
    identity.set_for(_account(request) if request.url.path.startswith("/api/") else None)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Basic hardening for installs reachable from the internet (e.g. Tailscale Funnel).
    Registered last, so it wraps everything, including the login check's 401/403 replies."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    return response


# ── auth ─────────────────────────────────────────────────────────────────────
@app.get("/api/auth/status")
def auth_status(request: Request):
    con = state()
    try:
        n_accounts = accounts.count(con)
        any_password = con.execute("SELECT 1 FROM accounts WHERE hash IS NOT NULL").fetchone() is not None
    finally:
        con.close()
    sess = _session(request)
    acct = sess["account"] if sess else None
    is_admin = bool(acct and acct["role"] == "admin")
    # In the HA add-on, a direct visitor must never get to create the first account.
    return {"setup_needed": n_accounts == 0 and not HA_INGRESS,
            "has_password": bool(acct and acct["hash"]) if acct else any_password,
            "logged_in": bool(sess), "user": accounts.public(acct) if acct else None,
            "role": acct["role"] if acct else None,
            "adult_unlocked": _adult_ok(sess), "adult_enabled": _adult_enabled(),
            "adult_allowed": bool(acct and acct["adult_allowed"]),
            "permissions": {k: accounts.allowed(acct, k) for k in accounts.PERMISSIONS} if acct else {},
            "connections_needed": is_admin and not cfg.connections(),
            "ha_ingress": bool(_ingress_path(request))}


def _adult_enabled():
    """The private section exists only when switched on (Settings) — off by default."""
    con = state()
    try:
        v = _setting(con, "adult_enabled")
    finally:
        con.close()
    return (v == "1") if v is not None else bool(cfg.get("adult.enabled", False))


def _new_session(request, response, account_id):
    tok = secrets.token_urlsafe(32)
    con = state()
    with con:
        con.execute("INSERT INTO sessions (token, created, expires, adult_until, account_id) VALUES (?,?,?,0,?)",
                    (tok, time.time(), time.time() + SESSION_DAYS * 86400, account_id))
        con.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
    con.close()
    response.set_cookie(COOKIE, tok, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
                        path=_base_path(request) + "/", secure=request.url.scheme == "https")


@app.post("/api/auth/setup")
async def auth_setup(request: Request, response: Response):
    """First run: create the admin account."""
    if HA_INGRESS:
        raise HTTPException(403, NO_PW_HA)
    body = await request.json()
    con = state()
    try:
        if accounts.count(con):
            raise HTTPException(409, "Already set up")
        try:
            aid = accounts.create(con, body.get("username") or "admin", body.get("password") or "", "admin", adult_allowed=True)
        except ValueError as e:
            raise HTTPException(400, str(e))
    finally:
        con.close()
    _new_session(request, response, aid)
    return {"ok": True}


_fails = {}


@app.post("/api/auth/login")
async def auth_login(request: Request, response: Response):
    ip = request.client.host if request.client else "?"
    recent = [t for t in _fails.get(ip, []) if t > time.time() - 300]
    if len(recent) >= 8:
        raise HTTPException(429, "Too many attempts; wait 5 minutes")
    body = await request.json()
    con = state()
    try:
        username = (body.get("username") or "").strip()
        if username:
            row = accounts.by_username(con, username)
        else:                                  # older clients: the only account with a password
            rows = con.execute("SELECT * FROM accounts WHERE hash IS NOT NULL").fetchall()
            row = rows[0] if len(rows) == 1 else None
        any_password = con.execute("SELECT 1 FROM accounts WHERE hash IS NOT NULL").fetchone() is not None
    finally:
        con.close()
    if not any_password and HA_INGRESS:
        raise HTTPException(403, NO_PW_HA)
    if not accounts.verify_password(row, body.get("password")):
        _fails[ip] = recent + [time.time()]
        raise HTTPException(401, "Wrong username or password")
    _new_session(request, response, row["id"])
    return {"ok": True}


@app.post("/api/auth/password")
async def auth_password(request: Request):
    """Set or change your own password. The current password is required too, except when
    coming through Home Assistant (already authenticated by HA) or setting it the first time."""
    sess = _session(request)
    if not sess:
        raise HTTPException(403, "Sign in first")
    acct = sess["account"]
    body = await request.json()
    con = state()
    try:
        row = accounts.get(con, acct["id"])
        if row["hash"] and not _ingress_path(request) and not accounts.verify_password(row, body.get("current")):
            raise HTTPException(403, "Current password is wrong")
        try:
            accounts.set_password(con, acct["id"], body.get("new") or "")
        except ValueError as e:
            raise HTTPException(400, str(e))
        with con:                              # sign out this person's other browsers
            con.execute("DELETE FROM sessions WHERE account_id=? AND token NOT LIKE 'ha:%' AND token <> ?",
                        (acct["id"], sess["token"]))
    finally:
        con.close()
    return {"ok": True}


# ── accounts (admin) and your own app identities ─────────────────────────────
@app.get("/api/accounts")
def api_accounts_list():
    con = state()
    try:
        return {"accounts": accounts.list_all(con)}
    finally:
        con.close()


@app.post("/api/accounts")
async def api_accounts_create(request: Request):
    body = await request.json()
    con = state()
    try:
        aid = accounts.create(con, body.get("username"), body.get("password") or "", body.get("role") or "member",
                              adult_allowed=bool(body.get("adult_allowed")),
                              can_request=bool(body.get("can_request", True)),
                              can_download=bool(body.get("can_download", False)),
                              can_upload=bool(body.get("can_upload", False)),
                              can_ask=bool(body.get("can_ask", False)),
                              can_music=bool(body.get("can_music", False)))
        acct = accounts.public(accounts.get(con, aid))
    except ValueError as e:
        raise HTTPException(400, str(e))
    finally:
        con.close()
    live._audit(STATE, "account.create", {"username": acct["username"], "role": acct["role"], "by": _account(request)["username"]}, "ok")
    return {"ok": True, "account": acct}


@app.patch("/api/accounts/{account_id}")
async def api_accounts_update(account_id: int, request: Request):
    body = await request.json()
    me = _account(request)
    con = state()
    try:
        row = accounts.get(con, account_id)
        if not row:
            raise HTTPException(404, "No such account")
        demoting = body.get("role") == "member" and row["role"] == "admin"
        if demoting and accounts.count(con, "admin") <= 1:
            raise HTTPException(400, "Omnarr needs at least one admin")
        try:
            accounts.update(con, account_id, **{k: body[k] for k in ("role", "username", *accounts.PERMISSIONS) if k in body})
            if body.get("password"):
                accounts.set_password(con, account_id, body["password"])
                with con:
                    con.execute("DELETE FROM sessions WHERE account_id=? AND token NOT LIKE 'ha:%'", (account_id,))
            if body.get("clear_pin"):
                with con:
                    con.execute("UPDATE accounts SET pin_salt=NULL, pin_hash=NULL WHERE id=?", (account_id,))
        except ValueError as e:
            raise HTTPException(400, str(e))
        acct = accounts.public(accounts.get(con, account_id))
    finally:
        con.close()
    changed = sorted(k for k in ("role", "username", "password", "clear_pin", *accounts.PERMISSIONS) if k in body)
    live._audit(STATE, "account.update", {"username": acct["username"], "changed": changed, "by": me["username"]}, "ok")
    return {"ok": True, "account": acct}


@app.delete("/api/accounts/{account_id}")
def api_accounts_delete(account_id: int, request: Request):
    me = _account(request)
    if account_id == me["id"]:
        raise HTTPException(400, "You can't delete your own account")
    con = state()
    try:
        row = accounts.get(con, account_id)
        if not row:
            raise HTTPException(404, "No such account")
        if row["role"] == "admin" and accounts.count(con, "admin") <= 1:
            raise HTTPException(400, "Omnarr needs at least one admin")
        accounts.delete(con, account_id)
    finally:
        con.close()
    live._audit(STATE, "account.delete", {"username": row["username"], "by": me["username"]}, "ok")
    message = _revoke_private_access(account_id, row["username"])
    if provision.mine(STATE, account_id):          # the app logins Omnarr made for them go too
        left = provision.remove_all(cfg, STATE, account_id)
        gone = ("Their app logins were removed" + (f", except in {', '.join(left)} (remove those by hand)" if left else "") + ".")
        message = f"{message} {gone}".strip() if message else gone
    return {"ok": True, **({"message": message} if message else {})}


# ── invitations: an admin makes a sign-up link (copy it, or have Omnarr email it) ──
@app.get("/api/accounts/invites")
def api_invites_list():
    con = state()
    try:
        return {"invites": accounts.list_invites(con), "email_enabled": bool(cfg.source("email"))}
    finally:
        con.close()


@app.post("/api/accounts/invites")
async def api_invites_create(request: Request):
    """{role, can_request, can_download, can_upload, adult_allowed, days, email?, note?, link_base}
    -> {url}. link_base is the address the inviter is using (the invitee must be able to reach it)."""
    body = await request.json()
    me = _account(request)
    con = state()
    try:
        public = (_setting(con, "public_url") or "").strip()
    finally:
        con.close()
    link_base = public or (body.get("link_base") or "").split("#")[0]   # a set public address wins
    if not link_base.startswith(("http://", "https://")):
        raise HTTPException(400, "link_base (the Omnarr address to put in the link) is required")
    con = state()
    try:
        token = accounts.create_invite(con, me["id"], body, body.get("days") or 7, body.get("email"), body.get("note"))
    finally:
        con.close()
    url = f"{link_base}#invite={token}"
    emailed, message = False, ""
    to = (body.get("email") or "").strip()
    if to:
        if not cfg.source("email"):
            message = "Email isn't set up (Settings → Connections → Email), so copy the link instead."
        else:
            from . import mailer
            try:
                await asyncio.to_thread(mailer.send, cfg.source("email"), to, f"{me['username']} invited you to Omnarr",
                                        f"{me['username']} has invited you to their media library on Omnarr.\n\n"
                                        f"Choose a username and password here (the link works once and expires in "
                                        f"{int(body.get('days') or 7)} days):\n\n{url}\n")
                emailed, message = True, f"Invitation emailed to {to}."
            except Exception as e:
                message = f"Couldn't send the email ({type(e).__name__}: {str(e)[:150]}). Copy the link instead."
    live._audit(STATE, "invite.create", {"by": me["username"], "email": to or None,
                                          "role": body.get("role") or "member"}, "emailed" if emailed else "link")
    return {"ok": True, "url": url, "emailed": emailed, "message": message}


@app.delete("/api/accounts/invites/{invite_id}")
def api_invites_revoke(invite_id: int):
    con = state()
    try:
        accounts.revoke_invite(con, invite_id)
    finally:
        con.close()
    return {"ok": True}


@app.get("/api/auth/invite/{token}")
def api_invite_check(token: str, request: Request):
    _invite_rate(request)
    con = state()
    try:
        row = accounts.find_invite(con, token)
        inviter = accounts.get(con, row["created_by"]) if row else None
    finally:
        con.close()
    if not row:
        raise HTTPException(404, "This invitation link has expired or was already used")
    return {"ok": True, "invited_by": inviter["username"] if inviter else None, "expires": row["expires"],
            "email": row["email"]}


@app.post("/api/auth/invite/{token}")
async def api_invite_accept(token: str, request: Request, response: Response):
    _invite_rate(request)
    body = await request.json()
    con = state()
    try:
        aid = accounts.accept_invite(con, token, body.get("username"), body.get("password") or "")
        acct = accounts.get(con, aid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    finally:
        con.close()
    live._audit(STATE, "invite.accept", {"username": acct["username"]}, "ok")
    notify.send(cfg, STATE, "account_joined", "New Omnarr account", f"{acct['username']} joined through an invitation.")
    _new_session(request, response, aid)
    return {"ok": True}


def _invite_rate(request):
    ip = "invite:" + (request.client.host if request.client else "?")
    recent = [t for t in _fails.get(ip, []) if t > time.time() - 300]
    if len(recent) >= 20:
        raise HTTPException(429, "Too many attempts; wait 5 minutes")
    _fails[ip] = recent + [time.time()]


@app.get("/api/me")
def api_me(request: Request):
    acct = _account(request)
    out = accounts.public(acct)
    out["uses_server_identity"] = acct["role"] == "admin" and not (acct["jellyfin_user"] and acct["abs_api_key"])
    return out


@app.post("/api/me")
async def api_me_update(request: Request):
    """Link your own Jellyfin user and Audiobookshelf API key (so playback and progress are
    yours). The ABS key is checked before it's saved; a masked key means "keep the stored one"."""
    acct = _account(request)
    body = await request.json()
    fields, message = {}, []
    if "jellyfin_user" in body:
        fields["jellyfin_user"] = body["jellyfin_user"]
        name = (body["jellyfin_user"] or "").strip()
        if name and cfg.source("jellyfin"):
            ok, msg = await asyncio.to_thread(registry.BY_KEY["jellyfin"]["test"], {**cfg.source("jellyfin"), "user": name})
            if not ok:
                raise HTTPException(400, msg)
            message.append(f"Jellyfin user {name} linked")
    key = body.get("abs_api_key")
    if key is not None and not str(key).startswith("••••"):
        fields["abs_api_key"] = key
        if str(key).strip() and cfg.source("abs"):
            abs_s = cfg.source("abs")
            ok, msg = await asyncio.to_thread(registry.BY_KEY["abs"]["test"], {"url": abs_s.get("url"), "api_key": str(key).strip()})
            if not ok:
                raise HTTPException(400, msg)
            message.append(msg)
    for k in ("email", "notify_email"):
        if k in body:
            fields[k] = body[k]
    # Your own BookBridge (KOSync) login, so the ebook and read-along readers sync your place.
    if "kosync_user" in body or ("kosync_key" in body and not str(body["kosync_key"] or "").startswith("••••")):
        user = str(body.get("kosync_user", acct["kosync_user"] or "") or "").strip()
        new_key = body.get("kosync_key")
        key = acct["kosync_key"] if new_key is None or str(new_key).startswith("••••") else str(new_key)
        fields["kosync_user"] = user
        if "kosync_key" in body and not str(body["kosync_key"] or "").startswith("••••"):
            fields["kosync_key"] = key
        s = cfg.source("bookbridge") or {}
        if user and key:
            if not s.get("sync_url"):
                raise HTTPException(400, "BookBridge position sync isn't set up on this server yet")
            ok, msg = await asyncio.to_thread(bookbridge_sync.check, {**s, "kosync_user": user, "kosync_key": key})
            if not ok:
                raise HTTPException(400, f"BookBridge: {msg}")
            message.append("BookBridge sync linked")
    con = state()
    try:
        accounts.update(con, acct["id"], **fields)
        out = accounts.public(accounts.get(con, acct["id"]))
    except ValueError as e:
        raise HTTPException(400, str(e))
    finally:
        con.close()
    live.invalidate("jf:")
    return {"ok": True, "account": out, "message": "; ".join(message) or "Saved"}


# ── your own logins in the server's apps ("Set up my apps"); no approval needed ──
_provision_lock = asyncio.Lock()


@app.get("/api/my-apps")
def api_my_apps(request: Request):
    acct = _account(request)
    can, have = provision.ready(cfg), provision.mine(STATE, acct["id"])
    enabled = _upload_settings()["app_signup"]
    apps = []
    for a in provision.ORDER:
        if not (can.get(a) or a in have):
            continue
        extra = have.get(a, {}).get("extra", {})
        apps.append({"key": a, "label": provision.LABELS[a], "about": provision.ABOUT[a],
                     "has": a in have, "login": extra.get("login") or have.get(a, {}).get("username", ""),
                     "kobo_endpoint": extra.get("kobo_endpoint", ""), "available": enabled and bool(can.get(a))})
    return {"enabled": enabled, "apps": apps, "username": acct["username"]}


@app.post("/api/my-apps")
async def api_my_apps_create(request: Request):
    acct = _account(request)
    if not _upload_settings()["app_signup"]:
        raise HTTPException(403, "Making your own app logins is turned off on this server")
    body = await request.json()
    apps = [a for a in body.get("apps") or [] if a in provision.ORDER]
    if not apps:
        raise HTTPException(400, "Pick at least one app")
    person = {**acct, "adult_allowed": bool(acct.get("adult_allowed")) and _adult_enabled()}
    async with _provision_lock:                        # one person at a time: the apps' admin forms aren't concurrent-safe
        try:
            out = await asyncio.to_thread(provision.create, cfg, STATE, person, apps, str(body.get("password") or ""))
        except provision.Failed as e:
            raise HTTPException(400, str(e))
    link = {k: v for k, v in out["link"].items() if not acct.get(k)}      # never replace a login someone linked themselves
    if link:
        con = state()
        try:
            accounts.update(con, acct["id"], **link)
        finally:
            con.close()
        live.invalidate("jf:")
    made = [r["app"] for r in out["results"] if r["ok"]]
    live._audit(STATE, "apps.create", {"username": acct["username"], "apps": made,
                                       "failed": [r["app"] for r in out["results"] if not r["ok"]]}, "ok" if made else "error")
    return {"results": out["results"]}


# ── private (adult) section: a PIN per person; unlock lasts adult.unlock_minutes (default 30) ──
def _set_adult(request, until):
    con = state()
    with con:
        con.execute("UPDATE sessions SET adult_until=? WHERE token=?", (until, (_session(request) or {}).get("token")))
    con.close()


def _adult_gate(request):
    if not _adult_enabled():
        raise HTTPException(404, "Adult section is disabled")
    acct = _account(request)
    if not acct:
        raise HTTPException(401, "Sign in first")
    if not acct["adult_allowed"]:
        raise HTTPException(403, "The private section isn't enabled for your account")
    return acct


@app.post("/api/adult/setup")
async def adult_setup(request: Request):
    acct = _adult_gate(request)
    pin = (await request.json()).get("pin")
    con = state()
    try:
        if accounts.get(con, acct["id"])["pin_hash"]:
            raise HTTPException(409, "PIN already set")
        try:
            accounts.set_pin(con, acct["id"], pin)
        except ValueError as e:
            raise HTTPException(400, str(e))
    finally:
        con.close()
    _set_adult(request, time.time() + 60 * int(cfg.get("adult.unlock_minutes", 30)))
    return {"ok": True}


@app.get("/api/adult/status")
def adult_status(request: Request):
    sess = _session(request)
    acct = sess["account"] if sess else None
    return {"enabled": _adult_enabled(), "allowed": bool(acct and acct["adult_allowed"]),
            "pin_set": bool(acct and acct["pin_hash"]),
            "unlocked": _adult_ok(sess), "until": (sess or {}).get("adult_until") or 0}


@app.post("/api/adult/unlock")
async def adult_unlock(request: Request):
    acct = _adult_gate(request)
    key = f"pin:{acct['id']}"
    recent = [t for t in _fails.get(key, []) if t > time.time() - 600]
    if len(recent) >= 5:
        raise HTTPException(429, "Too many attempts; wait 10 minutes")
    pin = str((await request.json()).get("pin") or "")
    con = state()
    try:
        row = accounts.get(con, acct["id"])
    finally:
        con.close()
    if not accounts.verify_pin(row, pin):
        _fails[key] = recent + [time.time()]
        raise HTTPException(401, "Wrong PIN")
    _set_adult(request, time.time() + 60 * int(cfg.get("adult.unlock_minutes", 30)))
    return {"ok": True}


@app.post("/api/adult/lock")
def adult_lock(request: Request):
    _set_adult(request, 0)
    return {"ok": True}


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response):
    tok = request.cookies.get(COOKIE)
    if tok:
        con = state()
        with con:
            con.execute("DELETE FROM sessions WHERE token=?", (tok,))
        con.close()
    response.delete_cookie(COOKIE, path=_base_path(request) + "/")
    return {"ok": True}


# ── search / browse ──────────────────────────────────────────────────────────
@app.get("/api/health")
def health():
    from .version import VERSION
    return {"ok": os.path.exists(INDEX), "version": VERSION}


# ── setup wizard: connections to the other apps ─────────────────────────────
BOOK_LIMITS = {"per_day": 50, "max_open": 50, "per_night": 20}


def _book_options():
    options = {}
    with closing(state()) as con:
        for key, defaults in (("counterparts", counterparts.DEFAULTS), ("autoalign", autoalign.defaults())):
            saved = json.loads(_setting(con, key) or "{}")
            options[key] = {field: saved.get(field, default) for field, default in defaults.items()}
            for field in BOOK_LIMITS.keys() & options[key].keys():
                options[key][field] = min(options[key][field], BOOK_LIMITS[field])
    return options


def _book_changes(body):
    changes = {}
    for key, current in _book_options().items():
        if key not in body:
            continue
        values = body[key]
        if not isinstance(values, dict) or values.keys() - current.keys():
            raise HTTPException(400, f"Invalid {key} settings")
        for field, value in values.items():
            if type(value) is not type(current[field]) or (field in BOOK_LIMITS and not 1 <= value <= BOOK_LIMITS[field]):
                raise HTTPException(400, f"Invalid {key} {field}")
        updated = {**current, **values}
        if key == "autoalign":
            for field, fmt in (("start", "%H:%M"), ("end", "%H:%M"), ("since", "%Y-%m-%d")):
                try:
                    if datetime.strptime(updated[field], fmt).strftime(fmt) != updated[field]:
                        raise ValueError
                except ValueError:
                    raise HTTPException(400, f"Invalid Storyteller {field}")
            if updated["start"] == updated["end"]:
                raise HTTPException(400, "Choose different start and end times for Storyteller")
            if updated["early_from"]:
                try:
                    if datetime.strptime(updated["early_from"], "%H:%M").strftime("%H:%M") != updated["early_from"]:
                        raise ValueError
                except ValueError:
                    raise HTTPException(400, "Invalid Storyteller early_from")
                if updated["early_from"] == updated["start"] or autoalign._between(updated["early_from"], updated["start"], updated["end"]):
                    raise HTTPException(400, "Choose an early start outside the Storyteller window")
                if not updated["idle_url"]:
                    raise HTTPException(400, "An early start needs the address that says when the computers are free")
            if updated["idle_url"]:
                try:
                    parts = urlsplit(updated["idle_url"])
                    if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0 or len(updated["idle_url"]) > 500:
                        raise ValueError
                except ValueError:
                    raise HTTPException(400, "Invalid Storyteller idle_url")
        changes[key] = json.dumps(updated)
    return changes


def _setup_options():
    return {"adult_enabled": _adult_enabled(), **_upload_settings(), **_book_options(),
            "server_time": datetime.now().astimezone().strftime("%H:%M %Z")}


@app.get("/api/setup/apps")
def setup_apps():
    return {"apps": registry.public_specs(cfg.connections(fresh=True)), "options": _setup_options()}


def _settings_from(app_key, body):
    if app_key not in registry.BY_KEY:
        raise HTTPException(404, "Unknown app")
    old = {k: v for k, v in (cfg.connections(fresh=True).get(app_key) or {}).items() if k != "enabled"}
    return registry.merge_secret(app_key, body.get("values") or {}, old)


def _run_test(app_key, settings):
    spec = registry.BY_KEY[app_key]
    missing = [f["label"] for f in spec["fields"] if f.get("required") and not settings.get(f["key"])
               and not (app_key in ("abs", "komga", "stash") and f["key"] == "api_key" and settings.get("db"))]
    if missing:
        return False, "Missing: " + ", ".join(missing)
    try:
        return spec["test"](settings)
    except Exception as e:                       # connection refused, DNS, bad JSON...
        return False, f"Could not connect: {e.__class__.__name__}: {str(e)[:200]}"


@app.post("/api/setup/apps/{app_key}/test")
async def setup_test(app_key: str, request: Request):
    """Test the values in the form (falls back to the stored secret when masked)."""
    settings = _settings_from(app_key, await request.json())
    ok, msg = await asyncio.to_thread(_run_test, app_key, settings)
    return {"ok": ok, "message": msg}


@app.post("/api/setup/apps/{app_key}")
async def setup_save(app_key: str, request: Request):
    body = await request.json()
    settings = _settings_from(app_key, body)
    ok, msg = await asyncio.to_thread(_run_test, app_key, settings)
    if not ok and not body.get("force"):
        return JSONResponse({"ok": False, "message": msg}, status_code=400)
    cfg.save_connection(app_key, settings, body.get("enabled", True))
    live._audit(STATE, "setup.save", {"app": app_key}, "ok" if ok else "saved; test failed")
    if not _index_lock.locked():
        threading.Thread(target=_reindex, daemon=True).start()
    return {"ok": True, "message": msg}


@app.delete("/api/setup/apps/{app_key}")
def setup_delete(app_key: str):
    cfg.delete_connection(app_key)
    live._audit(STATE, "setup.remove", {"app": app_key}, "ok")
    return {"ok": True}


@app.post("/api/setup/options")
async def setup_options(request: Request):
    body = await request.json()
    book_changes = _book_changes(body)
    pub = (body.get("public_url") or "").strip()
    if pub and not pub.startswith(("https://", "http://")):
        raise HTTPException(400, "The public address must start with https:// (or http://)")
    for key in ("upload_dir", "upload_audio_dir", "upload_comics_dir"):      # validate before saving anything
        path = (body.get(key) or "").strip()
        if path and not (os.path.isdir(path) and os.access(path, os.W_OK)):
            raise HTTPException(400, f"{path} isn't a writable folder inside Omnarr's container (mount it read-write)")
    con = state()
    with con:
        con.executemany("INSERT OR REPLACE INTO settings VALUES (?, ?)", book_changes.items())
        if "adult_enabled" in body:
            con.execute("INSERT OR REPLACE INTO settings VALUES ('adult_enabled', ?)", ("1" if body["adult_enabled"] else "0",))
        for key in ("upload_dir", "upload_audio_dir", "upload_comics_dir"):
            if key in body:
                con.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, (body[key] or "").strip()))
        if "app_signup" in body:
            con.execute("INSERT OR REPLACE INTO settings VALUES ('app_signup', ?)", ("1" if body["app_signup"] else "0",))
        if "upload_max_mb" in body:
            con.execute("INSERT OR REPLACE INTO settings VALUES ('upload_max_mb', ?)", (str(max(1, int(body["upload_max_mb"]))),))
        if "public_url" in body:
            con.execute("INSERT OR REPLACE INTO settings VALUES ('public_url', ?)", (pub.rstrip("/") + "/" if pub else "",))
    con.close()
    return {"ok": True, "options": _setup_options()}


@app.get("/api/search")
def api_search(request: Request):
    if not os.path.exists(INDEX):
        raise HTTPException(503, "Index is still being built")
    sess = _session(request)
    return search.search(INDEX, dict(request.query_params), _adult_ok(sess), account_id=sess["account"]["id"],
                         music_ok=accounts.allowed(sess["account"], "can_music"))


@app.get("/api/work/{wid}")
def api_work(wid: str, request: Request):
    w = search.work(INDEX, wid, _adult_ok(_session(request)), account_id=(_account(request) or {}).get('id'),
                    music_ok=accounts.allowed(_account(request), 'can_music'))
    if not w:
        raise HTTPException(404, "Not found")
    return w


@app.get("/api/status")
def api_status():
    return {"index": search.stats(INDEX) if os.path.exists(INDEX) else None,
            "refresh_minutes": cfg.get("index.refresh_minutes", 15), "indexing": _index_lock.locked()}


@app.post("/api/reindex")
def api_reindex():
    if _index_lock.locked():
        return {"started": False, "reason": "already running"}
    threading.Thread(target=_reindex, daemon=True).start()
    return {"started": True}


@app.post("/api/override")
async def api_override(request: Request):
    """Manual fix-ups: {"a": unit_key, "b": unit_key, "action": "merge"} or {"a": unit_key, "action": "split"}."""
    body = await request.json()
    action = body.get("action")
    if action not in ("merge", "split"):
        raise HTTPException(400, "action must be merge or split")
    con = state()
    with con:
        con.execute("INSERT OR REPLACE INTO overrides VALUES (?,?,?,?)",
                    (body.get("a"), body.get("b") or "", action, time.time()))
    con.close()
    threading.Thread(target=_reindex, daemon=True).start()
    return {"ok": True}


# ── requests ("Get it") ──────────────────────────────────────────────────────
BOOK_FORMATS = ("ebook", "audiobook")


def _library_index():
    """Lookup tables for matching outside works to the library:
    (kind, tmdb) -> work id for screens, and (kind, title key) -> [(work id, author surnames)]."""
    con = search.connect(INDEX)
    try:
        by_tmdb, by_title = {}, {}
        for wid_, kind, tmdb in con.execute(
                "SELECT e.work_id, w.kind, json_extract(e.extra,'$.ids.tmdb') FROM editions e JOIN works w ON w.id=e.work_id "
                "WHERE w.kind IN ('show','movie') AND json_extract(e.extra,'$.ids.tmdb') IS NOT NULL"):
            by_tmdb[("tv" if kind == "show" else "movie", str(tmdb))] = wid_
        for wid_, kind, title, authors in con.execute(
                "SELECT id, kind, title, authors FROM works WHERE kind IN ('book','comic','game','show','movie') AND hidden=0"):
            k = {"show": "tv"}.get(kind, kind)
            surnames = {normalize.surname(a) for a in json.loads(authors or "[]")}
            for v in normalize.variants(title):
                by_title.setdefault((k, v), []).append((wid_, surnames))
        return by_tmdb, by_title
    finally:
        con.close()


def _match_library(item, by_tmdb, by_title):
    if item["kind"] in ("movie", "tv") and item.get("tmdb"):
        # the id is authoritative: "The Last Airbender" (2010 film) must not match the
        # animated show just because the titles look alike
        return by_tmdb.get((item["kind"], str(item["tmdb"])))
    want = {normalize.surname(a) for a in item.get("authors") or []} - {""}
    for v in normalize.variants(item["label"]):
        for wid_, surnames in by_title.get((item["kind"], v), []):
            if not want or not surnames - {""} or want & surnames:
                return wid_
    return None


def _related_items(w):
    """Wikidata lookup for a work: by external ids (shows/movies) or title + author (books)."""
    con = state()
    try:
        if w["kind"] in ("show", "movie"):
            ids = {}
            for e in w["editions"]:
                for k, v in ((e.get("extra") or {}).get("ids") or {}).items():
                    ids.setdefault(k, v)
            clause = requests_.seed_from_ids(w["kind"], ids)
            if not clause:
                return []
            key = f"{w['kind']}:" + ",".join(f"{k}={ids[k]}" for k in sorted(ids) if k in ("tmdb", "tvdb", "imdb"))
            return requests_.related(con, clause, key)
        if w["kind"] in ("book", "comic"):
            surname = normalize.surname((w["authors"] or [""])[0])
            for t in normalize.lookup_titles(w["title"]):
                found = requests_.related(con, requests_.seed_from_book(t, surname), f"book:{t.lower()}|{surname}")
                if found:
                    return found             # the most specific title that Wikidata knows wins
        return []
    finally:
        con.close()


# ── suggestions ("For you") ─────────────────────────────────────────────────
SUGGEST_HOURS = 12
_suggest_running = set()
SUGGEST_TITLES = {"up_next": "Up next in your series", "library": "From your library",
                  "authors": "More from authors you collect", "themes": "Stories about what you love",
                  "screen": "Movies & shows you might like", "worlds": "From worlds you love"}


@app.get("/api/me/taste")
def api_my_taste(request: Request):
    """Your taste settings, plus the themes Omnarr has worked out from your library so far."""
    from . import taste
    aid = _account(request)["id"]
    st = state()
    try:
        row = st.execute("SELECT v FROM settings WHERE k=?", (f"sugg:{aid}",)).fetchone()
    finally:
        st.close()
    return {**taste.prefs(STATE, aid), "profile": (json.loads(row[0]) if row else {}).get("profile")}


@app.post("/api/me/taste")
async def api_my_taste_update(request: Request):
    """{library_is_read?, more?, less?}: saved, and suggestions are worked out again."""
    from . import taste
    aid = _account(request)["id"]
    body = await request.json()
    out = taste.set_prefs(STATE, aid, body.get("library_is_read"), body.get("more"), body.get("less"))
    st = state()
    with st:                                              # stale: the next visit to For you refreshes
        st.execute("UPDATE settings SET v=json_set(v, '$.at', 0) WHERE k=?", (f"sugg:{aid}",))
    st.close()
    return out


def _related_for_row(row):
    """requests_.related for an index row (books by title + author; screens by their ids)."""
    w = {"kind": row["kind"], "title": row["title"], "authors": json.loads(row.get("authors") or "[]"), "editions": []}
    if row["kind"] in ("movie", "show"):
        con = search.connect(INDEX)
        try:
            w["editions"] = [{"extra": json.loads(r[0] or "{}")} for r in
                             con.execute("SELECT extra FROM editions WHERE work_id=?", (row["id"],))]
        finally:
            con.close()
    return _related_items(w)


def _franchise(w):
    """'The Lord of the Rings: The Two Towers' and '…: The Return of the King' -> one franchise."""
    if w.get("universe"):
        return "u:" + w["universe"]
    words = [x for x in normalize.key(re.split(r"[:\-–(]", w.get("title") or "")[0]).split() if x not in ("the", "a", "an")]
    return "t:" + " ".join(words[:3])


def _owned_screens(works, seeds, limit=25):
    """[(work id, 'movie'|'tv', tmdb, weight, title)]: one title per franchise (six Tolkien films
    shouldn't decide every pick), the best-liked first, with a different mix each day."""
    import random
    con = search.connect(INDEX)
    try:
        tmdb = {wid_: str(t) for wid_, t in con.execute(
            "SELECT work_id, json_extract(extra,'$.ids.tmdb') FROM editions WHERE json_extract(extra,'$.ids.tmdb') IS NOT NULL")}
    finally:
        con.close()
    rows = [(wid_, "tv" if works[wid_]["kind"] == "show" else "movie", tmdb[wid_], wt, works[wid_]["title"])
            for wid_, wt in seeds.items() if works[wid_]["kind"] in ("movie", "show") and wid_ in tmdb and wt > 0]
    rng = random.Random(int(time.time() // 86400))
    rows.sort(key=lambda r: -(r[3] * rng.uniform(0.7, 1.3)))
    out, seen = [], set()
    for r in rows:
        f = _franchise(works[r[0]])
        if f not in seen:
            seen.add(f)
            out.append(r)
    return out[:limit]


TASTE_BUDGET = 200          # Open Library subject lookups per refresh (one a second), so a big library fills in over a few runs


def _taste(works, seeds, prefs):
    """Look up what this person's library is about (cached), and return (profile, scorer)."""
    from . import taste
    con = search.connect(INDEX)
    try:
        tmdb = {w_: str(t) for w_, t in con.execute(
            "SELECT work_id, json_extract(extra,'$.ids.tmdb') FROM editions WHERE json_extract(extra,'$.ids.tmdb') IS NOT NULL")}
    finally:
        con.close()

    def key(w):
        if w["kind"] in ("movie", "show"):
            return taste.screen_key(w["kind"], tmdb[w["id"]]) if w["id"] in tmdb else None
        return taste.book_key(w["title"], json.loads(w.get("authors") or "[]"))
    # A series (or film franchise) is one taste, not one per book: sixteen Wheel of Time novels
    # shouldn't outvote everything else. Look-ups go one per series first, so variety arrives early.
    def group(w):
        if w["kind"] in ("movie", "show"):
            return _franchise(w)
        return "s:" + w["series_key"] if w.get("series_key") else "w:" + w["id"]
    wanted, firsts, rest, seen_g = [], [], [], set()
    for wid_ in sorted(seeds, key=lambda x: -seeds[x]):
        w = works[wid_]
        k = key(w)
        if k and (w["kind"] in ("book", "comic") or cfg.source("seerr")):
            item = (k, w["kind"], w["title"], json.loads(w.get("authors") or "[]"), tmdb.get(wid_))
            (rest if group(w) in seen_g else firsts).append(item)
            seen_g.add(group(w))
    taste.fill(cfg, STATE, firsts + rest, budget=TASTE_BUDGET)
    groups = {}                                   # group -> [weight, title, Counter(terms), in seeds, members]
    from collections import Counter
    for wid_, w in works.items():
        k = key(w)
        ts = taste.terms(STATE, k) if k else None
        if not ts:
            continue
        g = groups.setdefault(group(w), [0.0, w["title"], Counter(), False, 0])
        g[2].update(set(ts))
        g[4] += 1
        if wid_ in seeds and seeds[wid_] > g[0]:
            g[0], g[1], g[3] = seeds[wid_], (w.get("series") or w["title"]) if w["kind"] in ("book", "comic") else w["title"], True

    def core(g):                                  # what a series is about: terms most of its books share
        need = 1 if g[4] <= 2 else max(2, round(0.4 * g[4]))
        return sorted(t for t, n in g[2].items() if n >= need)
    library_terms = [core(g) for g in groups.values()]
    seed_terms = {gk: (g[0], g[1], core(g)) for gk, g in groups.items() if g[3] and g[0] > 0}
    known = sum(1 for wid_ in seeds if key(works[wid_]) and taste.terms(STATE, key(works[wid_])))
    prof = taste.profile(seed_terms, library_terms)
    return prof, taste.scorer(prof, prefs), known


def _suggest_online(aid, admin):
    """The sections that need Wikidata/Seerr/Open Library: computed in the background, cached per person."""
    from . import suggest, taste
    try:
        prefs = taste.prefs(STATE, aid)
        con = search.connect(INDEX, aid)
        try:
            works, seeds = suggest.load(con, aid, admin, prefs["library_is_read"])
        finally:
            con.close()
        by_tmdb, by_title = _library_index()
        match = lambda it: _match_library(it, by_tmdb, by_title)
        prof, fit, known = _taste(works, seeds, prefs)
        st = state()
        try:
            recs = lambda kind, tmdb: requests_.seerr_recommendations(cfg, st, kind, tmdb) if cfg.source("seerr") else []
            seen = []                                # first pass: which titles TMDB suggests, so their keywords can be looked up
            suggest.screen_picks(works, seeds, lambda k, t: seen.extend(recs(k, t)) or recs(k, t), match, _owned_screens(works, seeds))
            if cfg.source("seerr"):
                taste.fill(cfg, STATE, [(taste.screen_key(r["kind"], r["tmdb"]), r["kind"], r.get("title") or "", [], r["tmdb"])
                                        for r in seen[:150]], budget=150)
            screen_fit = lambda rec: fit(taste.terms(STATE, taste.screen_key(rec["kind"], rec["tmdb"])) or [])
            screen = suggest.screen_picks(works, seeds, recs, match, _owned_screens(works, seeds), theme=screen_fit, per_seed=2)
            authors = suggest.more_by_authors(works, seeds, lambda a: taste.author_books(STATE, a), match, fit)
            themes = suggest.theme_picks(prof, lambda t: taste.subject_books(STATE, t), match, fit,
                                         skip_titles=[a["external"]["title"] for a in authors])
            worlds = suggest.worlds(works, seeds, _related_for_row, match,
                                    skip_tmdb={(s["external"]["kind"], str(s["external"]["tmdb"])) for s in screen})
            gaps = suggest.series_gaps(works, seeds, _related_for_row, match)
            for sec in (screen, worlds):            # not-owned screens: whether it's already requested
                for s in sec:
                    if s["external"]["kind"] in ("movie", "tv") and s["external"].get("tmdb") and not s["external"].get("poster") \
                            and cfg.source("seerr"):
                        try:
                            d = requests_.seerr_details(cfg, s["external"]["kind"], s["external"]["tmdb"])
                            if d:
                                s["external"].update(poster=d["poster"], status=d["status"], url=d["url"] or s["external"].get("url"))
                        except Exception:
                            pass
            top = sorted(prof["weights"], key=lambda t: -prof["weights"][t])[:15]
            with st:
                st.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (f"sugg:{aid}", json.dumps(
                    {"at": time.time(), "screen": screen, "worlds": worlds, "gaps": gaps, "authors": authors, "themes": themes,
                     "profile": {"themes": [{"term": t, "like": prof["examples"].get(t, [])} for t in top],
                                 "known": known, "seeds": len(seeds)}})))
        finally:
            st.close()
    except Exception as e:
        log.warning("suggestions for account %s failed: %s", aid, e)
    finally:
        _suggest_running.discard(aid)


@app.get("/api/suggestions")
def api_suggestions(request: Request, refresh: int = 0):
    """{sections: [{key, title, items: [{work | external, reason}]}], refreshing}. Adult items
    are never suggested. Library sections are computed now; the outside ones come from a
    per-person cache that refreshes in the background every SUGGEST_HOURS."""
    from . import suggest, taste
    sess = _session(request)
    aid = sess["account"]["id"]
    admin = sess["account"]["role"] == "admin"
    con = search.connect(INDEX, aid)
    try:
        works, seeds = suggest.load(con, aid, admin, taste.prefs(STATE, aid)["library_is_read"])
    finally:
        con.close()
    up = suggest.up_next(works, seeds)
    lib = suggest.from_library(works, seeds, suggest.profile(works, seeds), skip={c["work"]["id"] for c in up})
    st = state()
    try:
        row = st.execute("SELECT v FROM settings WHERE k=?", (f"sugg:{aid}",)).fetchone()
    finally:
        st.close()
    cached = json.loads(row[0]) if row else {}
    refreshing = False
    if (refresh or cached.get("at", 0) < time.time() - SUGGEST_HOURS * 3600) and aid not in _suggest_running:
        _suggest_running.add(aid)
        threading.Thread(target=_suggest_online, args=(aid, admin), daemon=True, name="suggest").start()
        refreshing = True
    sections = {"up_next": (up + cached.get("gaps", []))[:suggest.PER_SECTION], "library": lib,
                "authors": cached.get("authors", []), "themes": cached.get("themes", []),
                "screen": cached.get("screen", []), "worlds": cached.get("worlds", [])}
    return {"sections": [{"key": k, "title": SUGGEST_TITLES[k], "items": v} for k, v in sections.items() if v],
            "refreshing": refreshing or aid in _suggest_running,
            "updated": cached.get("at")}


@app.get("/api/work/{wid}/requests")
def api_work_requests(wid: str, request: Request):
    """What can be requested from this item: missing book formats, plus everything related to it
    (same franchise/series, adaptations, what it was based on), matched to the library."""
    w = search.work(INDEX, wid, _adult_ok(_session(request)), account_id=(_account(request) or {}).get('id'),
                    music_ok=accounts.allowed(_account(request), 'can_music'))
    if not w:
        raise HTTPException(404, "Not found")
    books_ok, screens_ok, games_ok = _can_request_books(), _can_request_screens(), _can_request_games()
    out = {"missing_formats": [], "adaptations": [], "shelfmark_enabled": books_ok,
           "seerr_enabled": screens_ok, "romarr_enabled": games_ok,
           # "choose a copy myself" lists Shelfmark's releases, so it needs Shelfmark itself
           "manual_pick": requests_.shelfmark_enabled(cfg)}
    if w.get("adult"):
        return out                           # private items are never looked up outside
    if w["kind"] == "book":
        out["missing_formats"] = [f for f in BOOK_FORMATS if f not in w["formats"]]
    found = _related_items(w)
    if not found:
        return out
    by_tmdb, by_title = _library_index()
    shown = {wid} | {x["id"] for k in ("series_works", "universe_works") for x in w.get(k) or []}
    seerr_lookups = 0
    for a in found:
        item = dict(a, status="unknown", in_library=None, poster="")
        owned = _match_library(a, by_tmdb, by_title)
        if owned in shown:
            continue                         # already on this page ("More in…")
        if owned:
            item["status"], item["in_library"] = "available", owned
        elif a["kind"] in ("movie", "tv") and a.get("tmdb") and cfg.source("seerr") and seerr_lookups < 16:
            seerr_lookups += 1
            try:
                d = requests_.seerr_details(cfg, a["kind"], a["tmdb"])
                if d:
                    item.update(status=d["status"], poster=d["poster"], url=d["url"] or a["url"],
                                label=d["title"] or a["label"], year=d["year"] or a["year"])
            except Exception as e:
                log.debug("seerr details failed: %s", e)
        elif a["kind"] in ("movie", "tv") and a.get("tmdb") and screens_ok:
            item["status"] = "not_requested"            # a webhook/plug-in takes screen requests (no Seerr)
        elif a["kind"] == "game":
            item.update(status="not_requested" if games_ok else "no_requester",
                        url=f"https://www.igdb.com/games/{a['igdb']}" if a.get("igdb") else a["url"])
        elif a["kind"] in ("book", "comic"):
            item["status"] = "not_requested" if books_ok else "no_requester"
        out["adaptations"].append(item)
    return out


def _can_request_books():
    return requests_.shelfmark_enabled(cfg) or extend.any_requester(cfg, ("ebook", "audiobook", "comic"))


def _can_request_screens():
    return bool(cfg.source("seerr")) or extend.any_requester(cfg, ("movie", "tv"))


def _can_request_games():
    return requests_.romarr_enabled(cfg) or extend.any_requester(cfg, ("game",))


def _send_custom(route, item):
    """A request handed to your own URL or a plug-in instead of a built-in app."""
    try:
        out = extend.send(cfg, route, item)
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}")
    live._audit(STATE, "request.custom", {"route": route[0] if route[0] == "webhook" else route[1], "title": item.get("title")}, "ok")
    return {"ok": True, "message": out.get("message") or "Sent"}


def _do_screen(body, account_id=None):
    route = extend.requester(cfg, "movie" if body["kind"] == "movie" else "tv")
    if route[0] in ("webhook", "plugin"):
        return _send_custom(route, {"format": body["kind"], "title": body.get("title") or "", "ids": {"tmdb": str(body["tmdb"])},
                                    "requested_by": account_id})
    try:
        out = requests_.seerr_request(cfg, body["kind"], body["tmdb"])
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    try:                                   # so the person who asked hears when it's watchable
        screenready.record(STATE, account_id, body["kind"], body["tmdb"], body.get("title") or "")
    except Exception as e:
        log.warning("couldn't remember the request for a ready notice: %s", e)
    return out


@app.post("/api/request/screen")
async def api_request_screen(request: Request):
    body = await request.json()
    if body.get("kind") not in ("movie", "tv") or not str(body.get("tmdb", "")).isdigit():
        raise HTTPException(400, "kind must be movie|tv and tmdb a number")
    if _needs_approval(request):
        title = (body.get("title") or "").strip()
        if not title:
            try:
                title = (requests_.seerr_details(cfg, body["kind"], body["tmdb"]) or {}).get("title") or ""
            except Exception:
                pass
        return _queue(request, "screen", title or f"{body['kind']} {body['tmdb']}", body)
    return _do_screen(body, (_account(request) or {}).get("id"))


# ── live detail, actions, activity ───────────────────────────────────────────
@app.get("/api/work/{wid}/live")
def api_work_live(wid: str, request: Request):
    """Fresh detail from the owning apps: episodes/seasons (TV), file + queue (movies),
    per-app reading positions + chapters (books)."""
    w = search.work(INDEX, wid, _adult_ok(_session(request)), account_id=(_account(request) or {}).get('id'),
                    music_ok=accounts.allowed(_account(request), 'can_music'))
    if not w:
        raise HTTPException(404, "Not found")
    try:
        if w["kind"] == "show":
            return {"kind": "show", **live.show_detail(cfg, w["editions"])}
        if w["kind"] == "movie":
            return {"kind": "movie", **live.movie_detail(cfg, w["editions"])}
        if w["kind"] == "book":
            return {"kind": "book", **live.book_detail(cfg, w["editions"])}
    except Exception as e:
        log.warning("live detail %s failed: %s", wid, e, exc_info=True)
        raise HTTPException(502, f"{type(e).__name__}: {e}")
    return {"kind": w["kind"]}


@app.post("/api/action")
async def api_action(request: Request):
    """Search / monitor actions on Sonarr & Radarr. Body: {action, ...ids}. Audited in state.db."""
    body = await request.json()
    name = body.pop("action", "")
    try:
        return live.run_action(cfg, STATE, name, body)
    except (ValueError, KeyError) as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(502, str(e))


BROWSER_VIDEO = {"h264", "avc1", "vp8", "vp9", "av1"}   # codecs every browser plays without help
BROWSER_FORMATS = {"mp4", "m4v", "mov", "webm"}


def _stash_video(scene_id, request):
    """A Stash scene for the in-app player (Private, unlocked): the file itself when the browser can
    play it, otherwise Stash's own HLS conversion. Both go through /api/stream/stash."""
    sess = _session(request)
    if not (cfg.source("stash") and _adult_ok(sess)) or not scene_id.isdigit():
        raise HTTPException(404, "Not found")
    q = """query($id:ID!){ findScene(id:$id){ id title resume_time
             files { basename duration format video_codec } paths { screenshot } } }"""
    try:
        with stash.client(cfg.source("stash"), timeout=30) as c:
            sc = c.post("/graphql", json={"query": q, "variables": {"id": scene_id}}).json()["data"]["findScene"]
    except Exception as e:
        raise HTTPException(502, f"Stash: {type(e).__name__}")
    if not sc or not sc.get("files"):
        raise HTTPException(404, "Not found")
    f = sc["files"][0]
    direct = (f.get("format") or "").lower() in BROWSER_FORMATS and (f.get("video_codec") or "").lower() in BROWSER_VIDEO
    mine, _ = playstate.get(STATE, identity.account_id.get(), "stash", scene_id)
    resume = max(mine, sc.get("resume_time") or 0) if _owner_identity(sess) else mine     # Stash's place is the owner's
    title = sc.get("title") or os.path.splitext(f.get("basename") or "")[0]
    _play_labels[f"stash:{scene_id}"] = title
    return {"type": "video", "source": "stash", "item_id": scene_id, "title": title,
            "mode": "direct" if direct else "hls",
            "url": f"api/stream/stash/scene/{scene_id}/stream" + ("" if direct else ".m3u8"),
            "duration": f.get("duration") or 0, "resume": resume, "subtitles": [],
            "poster": f"api/cover/stash:{scene_id}", "progress_sync": True, "app_sync": _owner_identity(sess)}


def _stash_progress(scene_id, position, finished):
    """Save the owner's place in Stash too (resume point; a finished play counts as a play)."""
    q = ("mutation($id:ID!){ sceneAddPlay(id:$id) { count } }" if finished else
         "mutation($id:ID!,$t:Float){ sceneSaveActivity(id:$id, resume_time:$t) }")
    try:
        with stash.client(cfg.source("stash"), timeout=15) as c:
            r = c.post("/graphql", json={"query": q, "variables": {"id": scene_id, "t": 0 if finished else position}})
        return r.status_code < 400 and not r.json().get("errors")
    except Exception as e:
        log.debug("stash progress failed: %s", e)
        return False


_episode_series = {}                                   # Jellyfin episode id -> series id (for progress)
_play_labels = {}                                      # item id -> "Show — S01E02 · Name" (for Who's playing)


# ── in-app playback ──────────────────────────────────────────────────────────
@app.get("/api/play/video/{item_id}")
def api_play_video(item_id: str, request: Request):
    """Jellyfin movie/episode id, or "plex:<ratingKey>" -> {url (direct or HLS through our
    proxy), resume, subtitles...}."""
    if item_id.startswith("stash:"):
        return _stash_video(item_id[6:], request)
    if item_id.startswith("plex:"):
        if not cfg.source("plex"):
            raise HTTPException(404, "Plex not configured")
        rk = item_id[5:]
        owner = _owner_identity(_session(request))      # Plex's token is the owner's
        try:
            info = play.plex_video_info(cfg, rk, owner)
        except Exception as e:
            raise HTTPException(502, f"Plex: {type(e).__name__}: {e}")
        mine, _ = playstate.get(STATE, identity.account_id.get(), "plex", rk)
        info["resume"] = max(info["resume"], mine) if owner else mine
        if info.get("series_id"):
            _episode_series[item_id] = info["series_id"][5:]
        if info.get("title"):
            _play_labels[item_id] = info["title"]
        info.update(progress_sync=True, app_sync=owner)
        return info
    if not cfg.source("jellyfin"):
        raise HTTPException(404, "Jellyfin not configured")
    try:
        uid = live._jf_user(cfg)                       # this person's Jellyfin user, or None
        info = play.video_info(cfg, item_id, uid or live._jf_user(cfg, owner=True))
    except Exception as e:
        raise HTTPException(502, f"Jellyfin: {type(e).__name__}: {e}")
    if not uid:                                        # never someone else's position: use your own
        info["resume"], _ = playstate.get(STATE, identity.account_id.get(), "jellyfin", item_id)
    if info.get("series_id"):
        _episode_series[item_id] = info["series_id"]
    if info.get("title"):
        _play_labels[item_id] = info["title"]
    info["progress_sync"] = True                       # always saved in Omnarr
    info["app_sync"] = bool(uid)                       # …and in Jellyfin when you have an identity there
    return info


@app.get("/api/play/audio/{item_id}")
def api_play_audio(item_id: str, request: Request):
    """Audiobookshelf library item id, or "music:<Jellyfin album or track id>" -> {tracks (through
    our proxy), chapters, resume}."""
    if item_id.startswith("music:"):
        if not cfg.source("jellyfin") or not accounts.allowed(_account(request), "can_music"):
            raise HTTPException(404, "Not found")
        try:
            info = play.music_info(cfg, item_id[6:], live._jf_user(cfg, owner=True))
        except Exception as e:
            raise HTTPException(502, f"Jellyfin: {type(e).__name__}: {e}")
        if not info:
            raise HTTPException(404, "Not found")
        info["resume"], _ = playstate.get(STATE, identity.account_id.get(), "music", item_id[6:])
        if info["resume"] and info["duration"] and info["resume"] > info["duration"] - 30:
            info["resume"] = 0                             # finished last time: start again
        _play_labels[item_id] = info["title"]
        info.update(progress_sync=True, app_sync=False)
        return info
    info = play.audio_info(cfg, item_id) if cfg.source("abs") else None
    if not info:
        raise HTTPException(404, "Not found")
    if not play.abs_token(cfg):
        info["resume"], _ = playstate.get(STATE, identity.account_id.get(), "abs", item_id)
    info["progress_sync"] = True
    info["app_sync"] = bool(play.abs_token(cfg))
    return info


@app.post("/api/play/progress")
async def api_play_progress(request: Request):
    """{source: jellyfin|abs, item_id, position (s), duration (s), finished} -> saved in the owning app."""
    b = await request.json()
    try:
        pos, dur = float(b.get("position") or 0), float(b.get("duration") or 0)
        if b.get("source") == "plex":
            rk = str(b.get("item_id") or "").removeprefix("plex:")
            playstate.record(STATE, identity.account_id.get(), "plex", rk, pos, dur, bool(b.get("finished")),
                             parent_id=_episode_series.get(f"plex:{rk}"), label=_play_labels.get(f"plex:{rk}"))
            ok = True
            if _owner_identity(_session(request)):
                ok = await asyncio.to_thread(play.plex_progress, cfg, rk, pos, dur, bool(b.get("finished")))
            return {"ok": ok}
        if b.get("source") == "stash":
            sid = str(b.get("item_id") or "")
            if not (sid.isdigit() and _adult_ok(_session(request))):
                raise HTTPException(404, "Not found")
            playstate.record(STATE, identity.account_id.get(), "stash", sid, pos, dur, bool(b.get("finished")),
                             label=_play_labels.get(f"stash:{sid}"))
            ok = True
            if _owner_identity(_session(request)):
                ok = await asyncio.to_thread(_stash_progress, sid, pos, bool(b.get("finished")))
            return {"ok": ok}
        if b.get("source") == "music":                   # kept in Omnarr only
            mid = str(b.get("item_id") or "").removeprefix("music:")
            playstate.record(STATE, identity.account_id.get(), "music", mid, pos, dur, bool(b.get("finished")),
                             label=_play_labels.get(f"music:{mid}"))
            return {"ok": True}
        if b.get("source") not in ("jellyfin", "abs"):
            raise HTTPException(400, "source must be jellyfin, abs, music, plex or stash")
        # always kept in Omnarr (so a single Omnarr account is enough)…
        playstate.record(STATE, identity.account_id.get(), b["source"], b["item_id"], pos, dur,
                         bool(b.get("finished")), parent_id=_episode_series.get(b["item_id"]),
                         label=_play_labels.get(b["item_id"]))
        ok = True
        # …and written to the app too when this person has an identity there
        if b["source"] == "jellyfin":
            uid = live._jf_user(cfg)
            if uid:
                ok = play.video_progress(cfg, uid, b["item_id"], pos, dur, bool(b.get("finished")))
        elif play.abs_token(cfg):
            ok = play.audio_progress(cfg, b["item_id"], pos, dur, bool(b.get("finished")))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}")
    return {"ok": ok}


@app.post("/api/play/stop")
async def api_play_stop(request: Request):
    b = await request.json()
    psid = str(b.get("play_session_id") or "")
    if psid.startswith("plex:") and cfg.source("plex"):
        try:
            await asyncio.to_thread(play.plex_stop, cfg, psid[5:])
        except Exception as e:
            log.debug("stop plex transcode failed: %s", e)
    elif psid and cfg.source("jellyfin"):
        try:
            play.video_stop(cfg, b["play_session_id"])
        except Exception as e:
            log.debug("stop transcode failed: %s", e)
    return {"ok": True}


PASS_HEADERS = ("content-type", "content-length", "content-range", "accept-ranges", "last-modified", "etag",
                "content-disposition")


async def _proxy(url, request, headers, prefix="/api/stream/jf", strip_base=""):
    from starlette.background import BackgroundTask
    from fastapi.responses import StreamingResponse
    import httpx as _httpx
    h = dict(headers)
    if request.headers.get("range"):
        h["Range"] = request.headers["range"]
    client = _httpx.AsyncClient(timeout=_httpx.Timeout(30, read=None))
    r = await client.send(client.build_request("GET", url, headers=h), stream=True)
    out = {k: v for k, v in r.headers.items() if k.lower() in PASS_HEADERS}
    ctype = r.headers.get("content-type", "")
    if "mpegurl" in ctype.lower() or url.split("?")[0].lower().endswith(".m3u8"):
        body = (await r.aread()).decode("utf-8", "replace")
        await r.aclose(); await client.aclose()
        if strip_base:                                     # Stash writes absolute links to itself
            body = body.replace(strip_base, "")
        return Response(play.rewrite_playlist(body, _base_path(request), prefix), status_code=r.status_code,
                        media_type=ctype or "application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})

    async def close():
        await r.aclose(); await client.aclose()
    return StreamingResponse(r.aiter_raw(), status_code=r.status_code, headers=out, background=BackgroundTask(close))


@app.get("/api/stream/jf/{path:path}")
async def api_stream_jf(path: str, request: Request):
    if not cfg.source("jellyfin"):
        raise HTTPException(404, "Jellyfin not configured")
    q = play._strip_key(str(request.url.query))
    url = f"{play._jf_base(cfg)}/{path}" + (f"?{q}" if q else "")
    return await _proxy(url, request, play._jf_headers(cfg))


@app.get("/api/stream/plex/{path:path}")
async def api_stream_plex(path: str, request: Request):
    """Plex files, HLS playlists/segments (relative segment paths resolve back to this route)."""
    from .connectors import plex
    s = cfg.source("plex")
    if not s:
        raise HTTPException(404, "Plex not configured")
    if not path.startswith(("library/parts/", "video/:/transcode/")):
        raise HTTPException(404, "Not found")              # only media, never the rest of Plex's API
    q = play._strip_key(str(request.url.query))
    h = {k: v for k, v in plex.headers(s).items() if k != "Accept"}      # media, not JSON
    return await _proxy(f"{plex.base(s)}/{path}" + (f"?{q}" if q else ""), request, h, "/api/stream/plex")


@app.get("/api/stream/stash/{path:path}")
async def api_stream_stash(path: str, request: Request):
    """Stash scene streams and HLS playlists/segments, for the unlocked Private section only."""
    s = cfg.source("stash")
    if not s or not _adult_ok(_session(request)) or not re.match(r"^scene/\d+/stream", path):
        raise HTTPException(404, "Not found")              # only scene media, never the rest of Stash's API
    q = play._strip_key(str(request.url.query))
    return await _proxy(f"{s['url'].rstrip('/')}/{path}" + (f"?{q}" if q else ""), request, {"ApiKey": s["api_key"]},
                        "/api/stream/stash", strip_base=s["url"].rstrip("/"))


@app.get("/api/stream/abs/{item_id}/{ino}")
async def api_stream_abs(item_id: str, ino: str, request: Request):
    if not cfg.source("abs"):
        raise HTTPException(404, "Audiobookshelf not configured")
    tok = play.abs_token(cfg, owner=True)              # reading files uses the server's key
    return await _proxy(f"{play.abs_base(cfg)}/api/items/{item_id}/file/{ino}", request, {"Authorization": f"Bearer {tok}"})


# ── save to device (can_download) ────────────────────────────────────────────
@app.get("/api/download/{unit_key:path}")
async def api_download(unit_key: str, request: Request, format: str = ""):
    """The original file of one edition (an ebook, read-along, audiobook, comic, movie or game)."""
    from . import files
    from urllib.parse import quote
    sess = _session(request)
    con = search.connect(INDEX)
    try:
        e = con.execute("""SELECT e.source, e.source_id, e.title, e.extra, w.kind, w.adult FROM editions e
                           JOIN works w ON w.id=e.work_id WHERE e.unit_key=?""", (unit_key,)).fetchone()
    finally:
        con.close()
    if not e or (e["adult"] and not _adult_ok(sess)):
        raise HTTPException(404, "Not found")
    if e["source"] not in files.DOWNLOADABLE or not cfg.source(e["source"]):
        raise HTTPException(400, "This item can't be downloaded")
    extra = json.loads(e["extra"] or "{}")
    try:
        if e["source"] == "calibre":
            f = files.calibre(cfg, e["source_id"], format)
        elif e["source"] == "storyteller":
            f = files.storyteller(cfg, e["source_id"])
        elif e["source"] == "abs":
            f = await asyncio.to_thread(files.abs_item, cfg, e["source_id"], play.abs_token(cfg, owner=True))
        elif e["source"] == "komga":
            f = files.komga_book(cfg, e["source_id"])
        elif e["source"] == "jellyfin":
            f = files.jellyfin_item(cfg, e["source_id"], e["kind"])
        elif e["source"] == "plex":
            f = await asyncio.to_thread(files.plex_item, cfg, e["source_id"], e["kind"])
        else:
            f = files.romm_rom(cfg, e["source_id"], extra.get("fs_name"))
    except files.NotDownloadable as ex:
        raise HTTPException(400, str(ex))
    live._audit(STATE, "download", {"by": sess["account"]["username"], "title": e["title"], "source": e["source"]}, "ok")
    if "path" in f:
        return FileResponse(f["path"], filename=f["filename"])
    resp = await _proxy(f["url"], request, f["headers"])
    if f.get("filename"):
        resp.headers["content-disposition"] = f"attachment; filename*=UTF-8''{quote(f['filename'])}"
    return resp


# ── in-app reading: comics (Komga pages) and ebooks (EPUB) ──────────────────
# Reading is like playing: anyone signed in can read what they can see. Comic pages stream one
# at a time; an ebook reader needs the whole EPUB. Positions are kept in Omnarr for everyone and
# also written to Komga for admins (Komga's API key is the owner's, so never for members).

def _reader_edition(unit_key, request):
    sess = _session(request)
    con = search.connect(INDEX)
    try:
        e = con.execute("""SELECT e.source, e.source_id, e.title, e.extra, w.title AS work_title, w.adult
                           FROM editions e JOIN works w ON w.id=e.work_id WHERE e.unit_key=?""", (unit_key,)).fetchone()
    finally:
        con.close()
    if not e or (e["adult"] and not _adult_ok(sess)) or e["source"] not in ("komga", "calibre", "storyteller"):
        raise HTTPException(404, "Not found")
    if not cfg.source(e["source"]):
        raise HTTPException(404, f"{e['source'].title()} is not connected")
    return e, sess


def _owner_identity(sess):
    return bool(sess) and sess["account"].get("role") == "admin"


def _iso_ts(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t or 0))


def _bridge(sess, e):
    """(settings with this person's KOSync login, BookBridge document id) when their place in this
    ebook or read-along syncs through BookBridge, else (None, None). Anyone who linked their own
    login uses it; admins without one use the server's (the owner's) login."""
    s = cfg.source("bookbridge") or {}
    if e["source"] not in ("calibre", "storyteller") or not s.get("sync_url") or not sess:
        return None, None
    acct = sess["account"]
    if acct.get("kosync_user") and acct.get("kosync_key"):
        s = {**s, "kosync_user": acct["kosync_user"], "kosync_key": acct["kosync_key"]}
    elif not _owner_identity(sess):
        return None, None
    if not bookbridge_sync.configured(s):
        return None, None
    doc = (bookbridge_sync.document_for_calibre(s, e["source_id"]) if e["source"] == "calibre"
           else bookbridge_sync.document_for_storyteller(s, e["source_id"]))
    return (s, doc) if doc else (None, None)


def _place_updated(aid, source, item_id):
    con = playstate._con(STATE)
    try:
        r = con.execute("SELECT updated FROM play_progress WHERE account_id=? AND source=? AND item_id=?",
                        (aid, source, str(item_id))).fetchone()
        return r["updated"] or 0 if r else 0
    finally:
        con.close()


@app.get("/api/read/info/{unit_key:path}")
def api_read_info(unit_key: str, request: Request):
    """How to read one edition: {mode: pages|epub, title, pages | file_url, resume, next/previous}."""
    from .connectors import komga
    e, sess = _reader_edition(unit_key, request)
    aid = identity.account_id.get()
    mine = playstate.get_place(STATE, aid, e["source"], e["source_id"])
    out = {"unit_key": unit_key, "title": e["title"] or e["work_title"], "source": e["source"],
           "progress_sync": True, "app_sync": False}
    # never kept on the device for anything in Private
    out["offline_allowed"] = bool(sess) and not e["adult"] and accounts.allowed(sess["account"], "can_download")
    if e["source"] in ("calibre", "storyteller"):
        if e["source"] == "calibre":
            fmts = set(json.loads(e["extra"] or "{}").get("formats") or [])
            if not fmts & {"EPUB", "KEPUB"}:
                raise HTTPException(400, "This book has no EPUB to read in the browser")
            out.update(mode="epub", file_url=f"api/read/file/{unit_key}")
        else:
            # A Storyteller read-along is ~1 GB with the narration inside: never sent whole. The
            # reader opens it as a folder (root_url + member path) and streams one clip at a time.
            _readalong_zip(e["source_id"])                # 400 now if the file isn't reachable
            out.update(mode="readalong", root_url=f"api/read/part/storyteller/{e['source_id']}/")
        resume = {"locator": (mine or {}).get("locator"), "xpath": None, "fraction": (mine or {}).get("position") or 0,
                  "finished": bool(mine and mine["finished"]), "from": "omnarr"}
        bb, bb_doc = _bridge(sess, e)
        if bb_doc:
            out["app_sync"] = True
            theirs = bookbridge_sync.get_position(bb, bb_doc)
            own_at = _place_updated(aid, e["source"], e["source_id"])
            if theirs and theirs["fraction"] > 0 and (not mine or (theirs["updated"] or 0) > own_at + 5):
                # BookBridge heard about a newer place (the Kobo, an audiobook...): start there
                resume.update(locator=None, xpath=theirs["xpath"] or None, fraction=theirs["fraction"],
                              finished=theirs["fraction"] >= 0.995, **{"from": theirs["device"] or "BookBridge"})
        out["resume"] = resume
        return out
    s = cfg.source("komga")
    if not komga.api_mode(s):
        raise HTTPException(400, "Reading comics needs a Komga API key (Settings → Connections)")
    try:
        with komga.client(s, timeout=30) as c:
            book = c.get(f"/api/v1/books/{e['source_id']}").json()
            pages = c.get(f"/api/v1/books/{e['source_id']}/pages").json() if (book.get("media") or {}).get("pagesCount") else []
            nxt = c.get(f"/api/v1/books/{e['source_id']}/next")
            prv = c.get(f"/api/v1/books/{e['source_id']}/previous")
    except Exception as ex:
        raise HTTPException(502, f"Komga: {type(ex).__name__}: {ex}")
    media = book.get("media") or {}
    out["series"] = book.get("seriesTitle") or ""
    out["next"] = f"komga:{nxt.json()['id']}" if nxt.status_code == 200 else None
    out["previous"] = f"komga:{prv.json()['id']}" if prv.status_code == 200 else None
    if not pages and media.get("mediaProfile") == "EPUB":         # a text EPUB kept in Komga
        out.update(mode="epub", file_url=f"api/read/file/{unit_key}",
                   resume={"locator": (mine or {}).get("locator"), "fraction": (mine or {}).get("position") or 0,
                           "finished": bool(mine and mine["finished"])})
        return out
    if not pages:
        raise HTTPException(400, "Komga hasn't analysed this book yet (no pages)")
    page, finished = (int(mine["position"] or 0), mine["finished"]) if mine else (0, False)
    when = _iso_ts(_place_updated(aid, "komga", e["source_id"])) if mine else ""
    rp = book.get("readProgress") or {}
    if _owner_identity(sess) and rp and str(rp.get("lastModified") or "")[:19] >= when:
        page, finished = int(rp.get("page") or 0), bool(rp.get("completed"))   # Komga's own reader was later
    out.update(mode="pages", app_sync=_owner_identity(sess),
               pages=[{"n": p["number"], "w": p.get("width"), "h": p.get("height"), "bytes": p.get("sizeBytes")} for p in pages],
               page_url=f"api/read/page/{e['source_id']}/",
               resume={"page": max(1, min(page or 1, len(pages))), "finished": finished})
    return out


def _readalong_zip(uuid):
    """Path of a Storyteller read-along EPUB, or 400 if Omnarr can't reach it."""
    from . import files
    try:
        return files.storyteller(cfg, uuid)["path"]
    except files.NotDownloadable as ex:
        raise HTTPException(400, f"{ex} (Storyteller's library folder must be mounted and set in Connections)")


@app.get("/api/read/part/{source}/{item_id}/{member:path}")
def api_read_part(source: str, item_id: str, member: str, request: Request):
    """One file from inside a read-along EPUB, as if the EPUB were a folder. Audio clips are
    streamed straight from the (uncompressed) zip with Range support so the player can seek."""
    from fastapi.responses import StreamingResponse
    from . import epubparts
    if source != "storyteller":
        raise HTTPException(404, "Not found")
    _reader_edition(f"{source}:{item_id}", request)
    path = _readalong_zip(item_id)
    info = epubparts.members(path).get(member)      # exact names only: no path tricks
    if not info:
        raise HTTPException(404, "Not found")
    ctype = epubparts.content_type(member)
    headers = {"Cache-Control": "private, max-age=86400"}
    if info.compress_type != 0:
        return Response(epubparts.read(path, info), media_type=ctype, headers=headers)
    offset, size = epubparts.stored_span(path, info)
    headers["Accept-Ranges"] = "bytes"
    rng = epubparts.parse_range(request.headers.get("range"), size)
    if request.headers.get("range") and not rng:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    start, end = rng or (0, size - 1)
    headers["Content-Length"] = str(end - start + 1)
    if rng:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(epubparts.iter_file(path, offset + start, end - start + 1),
                             status_code=206 if rng else 200, media_type=ctype, headers=headers)


@app.get("/api/read/page/{book_id}/{n}")
async def api_read_page(book_id: str, n: int, request: Request):
    """One comic page image from Komga (1-based)."""
    _reader_edition(f"komga:{book_id}", request)
    s = cfg.source("komga") or {}
    if not s.get("api_key"):
        raise HTTPException(400, "Reading comics needs a Komga API key")
    resp = await _proxy(f"{s['url'].rstrip('/')}/api/v1/books/{book_id}/pages/{int(n)}", request,
                        {"X-API-Key": s["api_key"]})
    if resp.status_code == 200:
        resp.headers["cache-control"] = "private, max-age=86400"
    return resp


@app.get("/api/read/file/{unit_key:path}")
async def api_read_file(unit_key: str, request: Request):
    """The EPUB behind the ebook reader (Calibre: EPUB, else KEPUB; Komga: the book file)."""
    from . import files
    e, _ = _reader_edition(unit_key, request)
    if e["source"] == "calibre":
        fmts = set(json.loads(e["extra"] or "{}").get("formats") or [])
        try:
            f = files.calibre(cfg, e["source_id"], "EPUB" if "EPUB" in fmts else "KEPUB")
        except files.NotDownloadable as ex:
            raise HTTPException(400, str(ex))
        return FileResponse(f["path"], media_type="application/epub+zip",
                            headers={"Cache-Control": "private, max-age=3600"})
    f = files.komga_book(cfg, e["source_id"])
    resp = await _proxy(f["url"], request, f["headers"])
    if "content-disposition" in resp.headers:             # read inline, don't save
        del resp.headers["content-disposition"]
    return resp


@app.post("/api/read/progress")
async def api_read_progress(request: Request):
    """{unit_key, page, pages} for comics or {unit_key, fraction, locator} for ebooks; finished optional."""
    from .connectors import komga
    b = await request.json()
    e, sess = _reader_edition(str(b.get("unit_key") or ""), request)
    finished = bool(b.get("finished"))
    if b.get("page") is not None:
        page, pages = max(1, int(b["page"])), max(1, int(b.get("pages") or 1))
        playstate.record(STATE, identity.account_id.get(), e["source"], e["source_id"], page, pages, finished)
        finished = finished or page >= pages
        if e["source"] == "komga" and _owner_identity(sess):
            def patch():
                with komga.client(cfg.source("komga"), timeout=15) as c:
                    c.patch(f"/api/v1/books/{e['source_id']}/read-progress", json={"page": page, "completed": finished})
            try:
                await asyncio.to_thread(patch)
            except Exception as ex:
                log.warning("komga read-progress failed: %s", ex)
                return {"ok": True, "app_sync": False}
        return {"ok": True, "app_sync": e["source"] == "komga" and _owner_identity(sess)}
    fraction = min(1.0, max(0.0, float(b.get("fraction") or 0)))
    locator = str(b.get("locator") or "")[:2000] or None
    playstate.record(STATE, identity.account_id.get(), e["source"], e["source_id"], fraction, 1.0,
                     finished or fraction >= 0.995, locator=locator)
    bb, bb_doc = await asyncio.to_thread(_bridge, sess, e)
    if bb_doc and fraction > 0:
        xpath = str(b.get("xpath") or "")[:1000]
        bookbridge_sync.put_position(bb, bb_doc, 1.0 if finished else fraction,
                                     xpath if xpath.startswith("/body/DocFragment[") else "",
                                     device_id=f"omnarr-{identity.account_id.get()}")
    return {"ok": True, "app_sync": bool(bb_doc)}


# ── uploads (can_upload): into drop-off folders an admin chooses ────────────
UPLOAD_TYPES = {"book": {"epub", "kepub", "azw3", "mobi", "pdf", "fb2", "djvu", "cbz", "cbr", "cb7"},
                "audio": {"m4b", "m4a", "mp3", "aac", "flac", "ogg", "opus"}}


def _upload_settings():
    con = state()
    try:
        return {"upload_dir": _setting(con, "upload_dir") or "", "upload_audio_dir": _setting(con, "upload_audio_dir") or "",
                "upload_comics_dir": _setting(con, "upload_comics_dir") or "",
                "upload_max_mb": int(_setting(con, "upload_max_mb") or 2048), "public_url": _setting(con, "public_url") or "",
                "app_signup": (_setting(con, "app_signup") or "1") == "1"}
    finally:
        con.close()


@app.get("/api/upload")
def api_upload_info():
    s = _upload_settings()
    return {"books_enabled": bool(s["upload_dir"] or s["upload_comics_dir"]), "audio_enabled": bool(s["upload_audio_dir"]),
            "comics_enabled": bool(s["upload_comics_dir"]),
            "max_mb": s["upload_max_mb"], "types": {k: sorted(v) for k, v in UPLOAD_TYPES.items()}}


COMIC_EXTS = {"cbz", "cbr", "cb7"}


def _file_comic(tmp, name, ext, comics_dir):
    """Put an uploaded comic into the comics folder (a folder per comic, as Komga likes): comic
    archives as they are, comic EPUBs repacked as CBZ. Returns the new path, or None when the
    file isn't a comic (it then goes to the books drop-off as usual)."""
    from . import comicpack, files
    if ext == "epub":
        info = comicpack.inspect(tmp)
        if not info["comic"]:
            return None
        stem = files.safe_name(info["title"] or name.rsplit(".", 1)[0])
        folder = os.path.join(comics_dir, stem)
        os.makedirs(folder, exist_ok=True)
        out = os.path.join(folder, f"{stem}.cbz")
        n = 2
        while os.path.exists(out):
            out = os.path.join(folder, f"{stem} ({n}).cbz")
            n += 1
        try:
            comicpack.to_cbz(tmp, out + ".part")
            os.replace(out + ".part", out)
        finally:
            if os.path.exists(out + ".part"):
                os.remove(out + ".part")
        os.remove(tmp)
        return out
    stem = name.rsplit(".", 1)[0]
    folder = os.path.join(comics_dir, stem)
    os.makedirs(folder, exist_ok=True)
    out = os.path.join(folder, name)
    n = 2
    while os.path.exists(out):
        out = os.path.join(folder, f"{stem} ({n}).{ext}")
        n += 1
    shutil.move(tmp, out)
    return out


@app.post("/api/upload")
async def api_upload(request: Request):
    """Multipart upload of one or more files. Ebooks and comics go to the books drop-off folder
    (e.g. your Calibre-Web-Automated ingest), audiobooks to the audio folder (a folder each)."""
    from . import files
    s = _upload_settings()
    me = _account(request)["username"]
    form = await request.form()
    results = []
    comics_dir = s["upload_comics_dir"] if s["upload_comics_dir"] and os.path.isdir(s["upload_comics_dir"]) else ""
    comics_added = False
    for item in form.getlist("files"):
        name = files.safe_name(getattr(item, "filename", "") or "upload")
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        kind = next((k for k, exts in UPLOAD_TYPES.items() if ext in exts), None)
        dest = {"book": s["upload_dir"], "audio": s["upload_audio_dir"]}.get(kind or "")
        if kind == "book" and comics_dir and (ext in COMIC_EXTS or ext == "epub" and not dest):
            dest = dest or comics_dir                  # the .part file waits next to its final home
        if not kind:
            results.append({"file": name, "ok": False, "message": f".{ext or '?'} files aren't accepted"})
            continue
        if not dest or not os.path.isdir(dest):
            results.append({"file": name, "ok": False, "message": "Uploads for this type aren't set up (ask an admin)"})
            continue
        if kind == "audio":                        # Audiobookshelf wants a folder per book
            dest = os.path.join(dest, "Uploads", name.rsplit(".", 1)[0])
            os.makedirs(dest, exist_ok=True)
        final = os.path.join(dest, name)
        n = 2
        while os.path.exists(final):
            stem, dot, e2 = name.rpartition(".")
            final = os.path.join(dest, f"{stem} ({n}).{e2}")
            n += 1
        tmp = final + ".part"                      # ingest tools skip .part files until renamed
        size, limit = 0, s["upload_max_mb"] * 1024 * 1024
        try:
            with open(tmp, "wb") as out:
                while chunk := await item.read(1024 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise ValueError(f"larger than {s['upload_max_mb']} MB")
                    out.write(chunk)
            comic = await asyncio.to_thread(_file_comic, tmp, name, ext, comics_dir) \
                if kind == "book" and comics_dir and (ext in COMIC_EXTS or ext == "epub") else None
            if comic:
                final = comic
            elif ext in COMIC_EXTS and comics_dir:
                raise ValueError("couldn't file it with the comics")
            elif not s["upload_dir"]:
                os.remove(tmp)                         # comics-only setup: a non-comic EPUB has nowhere to go
                results.append({"file": name, "ok": False, "message": "Book uploads aren't set up (ask an admin); only comics are"})
                continue
            else:
                os.replace(tmp, final)
        except Exception as ex:
            if os.path.exists(tmp):
                os.remove(tmp)
            results.append({"file": name, "ok": False, "message": f"Upload failed: {ex}"})
            continue
        if comic:
            comics_added = True
        live._audit(STATE, "upload", {"by": me, "file": os.path.basename(final), "bytes": size,
                                      "kind": "comic" if comic else kind}, "ok")
        notify.send(cfg, STATE, "upload", "New upload", f"{me} uploaded {os.path.basename(final)}.")
        results.append({"file": os.path.basename(final), "ok": True,
                        "message": "Added to your comics; it appears in a minute" if comic
                        else "Uploaded; it appears after the next library scan"})
    if comics_added and komga.api_mode(cfg.source("komga")):
        threading.Thread(target=komga.scan_all, args=(cfg, STATE), daemon=True).start()
    if not results:
        raise HTTPException(400, "No files received (field name: files)")
    return {"ok": all(r["ok"] for r in results), "results": results}


@app.get("/api/activity")
def api_activity(request: Request):
    out = live.activity(cfg)
    out["wanted_books"] = [w for w in wanted.list_all(STATE) if w["status"] != "done"]
    if _owner_identity(_session(request)):              # who's playing what: admins only
        out["watching"] = watching.activity(STATE, INDEX)
    else:
        out.pop("health", None)                          # the apps' own problems: admins only
    return out


@app.get("/api/request/game/platforms")
def api_game_platforms():
    try:
        return {"enabled": requests_.romarr_enabled(cfg), "platforms": requests_.game_platforms(cfg)}
    except Exception as e:
        raise HTTPException(502, f"ROMarr: {e}")


def _do_game(body, account_id=None):
    route = extend.requester(cfg, "game")
    if route[0] in ("webhook", "plugin"):
        return _send_custom(route, {"format": "game", "title": body["game"].strip(), "platform": body["platform"].strip(),
                                    "requested_by": account_id})
    try:
        return requests_.game_request(cfg, body["game"].strip(), body["platform"].strip())
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@app.post("/api/request/game")
async def api_request_game(request: Request):
    body = await request.json()
    game, platform = (body.get("game") or "").strip(), (body.get("platform") or "").strip()
    if not game or not platform:
        raise HTTPException(400, "game and platform are required")
    if _needs_approval(request):
        return _queue(request, "game", f"{game} ({platform})", body)
    return _do_game(body)


@app.get("/api/request/search")
def api_request_search(q: str):
    """Search Seerr for movies/TV not in the library."""
    return {"results": requests_.seerr_search(cfg, q) if q.strip() else []}


@app.get("/api/request/book/search")
def api_book_search(q: str):
    """Books and comics to request from search. With Shelfmark this is its metadata search (covers,
    authors, years); with only a webhook or plug-in taking book requests, the typed title itself."""
    q = q.strip()
    if not q or not _can_request_books():
        return {"results": [], "enabled": _can_request_books(), "manual_pick": False}
    shelfmark = requests_.shelfmark_enabled(cfg)
    if not shelfmark:
        return {"results": [{"kind": "book", "title": q, "label": q, "authors": [], "year": "", "poster": "",
                             "status": "not_requested", "in_library": None}], "enabled": True, "manual_pick": False}
    try:
        by_tmdb, by_title = _library_index()
    except sqlite3.Error as e:                     # index not built yet: still search, just don't mark owned copies
        log.debug("library index unavailable: %s", e)
        by_tmdb, by_title = {}, {}
    out, seen = [], set()
    try:                                           # Shelfmark searches comics as ebooks: one search covers both
        cands = requests_.book_candidates(cfg, q, wanted.shelfmark_type("ebook"))
    except Exception as e:
        raise HTTPException(502, f"Shelfmark: {e}")
    # Shelfmark matches titles, so "Stephen King" finds books *about* him. If the search is an
    # author (one in your library, even misspelled, or a well-known one), list their books first.
    author, corrected, by_author = _book_search_author(q), False, []
    if author:
        corrected = normalize.key(author["name"]) != normalize.key(q)
        from . import suggest, taste
        for it in taste.author_works(STATE, author["key"]):
            if it.get("year") and it["year"] <= suggest.THIS_YEAR and not suggest.BUNDLE.search(it["title"]) \
                    and not suggest.JUNK.search(it["title"]) and not suggest.NOT_ENGLISH.search(it["title"]):
                by_author.append({"title": it["title"], "authors": [author["name"]], "year": it["year"], "cover": it.get("poster")})
    wants_set = re.search(r"\b(box|set|collection|omnibus|bundle)\b", q, re.I)
    singles = sorted(cands, key=lambda c: 0 if wants_set or not suggest_bundle(c.get("title") or "") else 1)
    for c in by_author + singles:
        title = (c.get("title") or "").strip()
        authors = c.get("authors") or []
        key = (normalize.key(title), normalize.surname(authors[0]) if authors else "")
        if not title or key in seen or wanted.JUNK.search(title):
            continue
        seen.add(key)
        # "any_format": the person picks ebook, audiobook or comic, since search can't tell them apart
        item = {"kind": "book", "title": title, "label": title, "authors": authors, "year": c.get("year") or "",
                "poster": c.get("cover") or "", "status": "not_requested", "in_library": None, "any_format": True}
        owned = _match_library(item, by_tmdb, by_title)
        if owned:
            item.update(status="available", in_library=owned)
        out.append(item)
        if len(out) == (24 if author else 10):
            break
    if author:                                     # the ones you don't have yet first
        out.sort(key=lambda it: it["status"] == "available")
    return {"results": out, "enabled": True, "manual_pick": True,
            "author": author["name"] if author else "", "corrected": corrected}


def _library_authors():
    try:
        con = search.connect(INDEX)
        try:
            return {a.strip() for (authors,) in con.execute("SELECT authors FROM works WHERE kind IN ('book','comic') AND hidden=0")
                    for a in json.loads(authors or "[]") if a.strip()}
        finally:
            con.close()
    except sqlite3.Error:                          # index not built yet
        return set()


def suggest_bundle(title):
    from . import suggest
    return bool(suggest.BUNDLE.search(title) or re.search(r" / ", title))


def _book_search_author(q):
    """{name, key} when a book search looks like an author: closest to one in your library (so
    'Steven King' finds your Stephen King), else a well-known author with that name."""
    import difflib
    from . import taste
    words = q.split()
    if not 1 <= len(words) <= 4:
        return None
    names = _library_authors()
    ql = q.lower().strip()
    best, score = None, 0.0
    for n in names:
        r = difflib.SequenceMatcher(None, n.lower(), ql).ratio()
        if len(words) == 1 and normalize.surname(n) == ql:
            r = max(r, 0.95)                       # "Atwood"
        if r > score:
            best, score = n, r
    name = best if score >= 0.85 else (q if len(words) >= 2 else None)
    if not name:
        return None
    return taste.find_author(STATE, name, min_works=3 if best and score >= 0.85 else 10)


@app.get("/api/devices")
def api_devices():
    """The "Your devices" page: the admin's notes and the outside-app addresses they filled in."""
    con = state()
    try:
        conf = devices.load(_setting(con, devices.KEY))
        public = (_setting(con, "public_url") or "").strip()
    finally:
        con.close()
    return {"public_url": public, **devices.visible(conf)}


@app.get("/api/setup/devices")
def api_devices_settings():
    con = state()
    try:
        return {**devices.clean(devices.load(_setting(con, devices.KEY))), "app_signup": (_setting(con, "app_signup") or "1") == "1"}
    finally:
        con.close()


@app.post("/api/setup/devices")
async def api_devices_save(request: Request):
    body = await request.json()
    signup = body.pop("app_signup", None) if isinstance(body, dict) else None
    try:
        conf = devices.clean(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    con = state()
    with con:
        con.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (devices.KEY, json.dumps(conf)))
        if signup is not None:
            con.execute("INSERT OR REPLACE INTO settings VALUES ('app_signup', ?)", ("1" if signup else "0",))
    con.close()
    return {"ok": True, "settings": {**conf, "app_signup": _upload_settings()["app_signup"]}}


@app.get("/api/request/book/candidates")
def api_book_candidates(format: str, request: Request, work: str = "", title: str = "", author: str = ""):
    """Shelfmark candidates for a library work, or for any title + author (related works)."""
    if format not in wanted.FORMATS:
        raise HTTPException(400, "format must be ebook, audiobook or comic")
    if work:
        w = search.work(INDEX, work, _adult_ok(_session(request)))
        if not w:
            raise HTTPException(404, "Not found")
    elif title.strip():
        w = {"title": title.strip(), "authors": [author.strip()] if author.strip() else []}
    else:
        raise HTTPException(400, "work or title required")
    query = " ".join(x for x in (w["title"], (w["authors"] or [""])[0]) if x)
    try:
        cands = requests_.book_candidates(cfg, query, wanted.shelfmark_type(format))
    except Exception as e:
        raise HTTPException(502, f"Shelfmark: {e}")
    # Metadata search ranks by popularity; put the book that IS this one first
    # (same author surname + title match), and drop study guides / summaries.
    author = (w["authors"] or [""])[0]
    def score(c):
        s = normalize.same_book(w["title"], author, c["title"] or "", (c["authors"] or [""])[0])
        return s - (1 if wanted.JUNK.search(c["title"] or "") else 0)
    cands.sort(key=score, reverse=True)
    return {"query": query, "candidates": cands[:8]}


@app.get("/api/request/book/releases")
def api_book_releases(provider: str, book_id: str, format: str):
    if format not in wanted.FORMATS:
        raise HTTPException(400, "format must be ebook, audiobook or comic")
    try:
        return {"releases": requests_.book_releases(cfg, provider, book_id, wanted.shelfmark_type(format))}
    except Exception as e:
        raise HTTPException(502, f"Shelfmark: {e}")


@app.post("/api/request/book/download")
async def api_book_download(request: Request):
    body = await request.json()
    rel = body.get("release")
    if not isinstance(rel, dict) or "source" not in rel or "source_id" not in rel:
        raise HTTPException(400, "release with source and source_id required")
    if _needs_approval(request):
        return _queue(request, "book_download", body.get("title") or rel.get("title") or "a book", body)
    return _do_book_download(body, (_account(request) or {}).get("id"))


def _do_book_download(body, account_id=None):
    rel = body["release"]
    try:
        out = requests_.book_download(cfg, rel)
    except Exception as e:
        raise HTTPException(502, f"Shelfmark: {e}")
    # Track it: if this copy fails, the wanted-list job finds another one.
    w = search.work(INDEX, body.get("work") or "", True) if body.get("work") else None
    fmt = body.get("format") if body.get("format") in wanted.FORMATS else rel.get("content_type")
    if fmt in wanted.FORMATS:
        wanted.add(STATE, (w or {}).get("title") or body.get("title") or rel.get("title") or "",
                   normalize.primary_author("; ".join((w or {}).get("authors") or [body.get("author") or ""])),
                   fmt, work_id=(w or {}).get("id"), provider=body.get("provider"), book_id=body.get("book_id"),
                   current=rel.get("source_id"), current_title=rel.get("title"), account_id=account_id)
    return out


# ── wanted books (keep looking until it arrives) ─────────────────────────────
@app.get("/api/wanted")
def api_wanted_list():
    return {"items": wanted.list_all(STATE), "retry_days": wanted.RETRY_DAYS}


@app.post("/api/wanted")
async def api_wanted_add(request: Request):
    """{work, format} or {title, author, format} -> keep looking for that format of this book
    (or a book/comic not in the library yet), picking a copy automatically."""
    body = await request.json()
    fmt = body.get("format")
    w = search.work(INDEX, body.get("work") or "", _adult_ok(_session(request))) if body.get("work") else None
    if not w and (body.get("title") or "").strip():
        w = {"id": None, "title": body["title"].strip(), "authors": [(body.get("author") or "").strip()]}
    if not w or fmt not in wanted.FORMATS:
        raise HTTPException(400, "work (or title) and format (ebook|audiobook|comic) required")
    payload = {"title": w["title"], "author": normalize.primary_author("; ".join(w["authors"] or [])),
               "format": fmt, "work": w["id"],
               "provider": body.get("provider"), "book_id": body.get("book_id")}
    if _needs_approval(request):
        return _queue(request, "wanted", f"{w['title']} ({fmt})", payload)
    return _do_wanted(payload, _account(request)["id"])


def _do_wanted(p, account_id=None):
    wid = wanted.add(STATE, p["title"], p.get("author") or "", p["format"], work_id=p.get("work"),
                     provider=p.get("provider"), book_id=p.get("book_id"), account_id=account_id)
    threading.Thread(target=_wanted_tick, daemon=True).start()       # first search right away
    return {"ok": True, "id": wid}


# ── approvals: "can ask" members' requests wait here for an admin ────────────
QUEUE_SCHEMA = """CREATE TABLE IF NOT EXISTS request_queue (
  id INTEGER PRIMARY KEY, account_id INTEGER, kind TEXT, title TEXT, payload TEXT, created REAL,
  status TEXT, decided_by TEXT, decided_at REAL, note TEXT)"""


# ── private access: people ask, an admin approves, Omnarr creates a Tailscale share invite ──
ACCESS_SCHEMA = """CREATE TABLE IF NOT EXISTS private_access (
  account_id INTEGER PRIMARY KEY, invite_id TEXT, invite_url TEXT, created REAL, accepted_by TEXT)"""


def _do_private_access(payload, account_id):
    s = cfg.source("tailscale")
    if not tailnet.enabled(s):
        raise HTTPException(400, "Tailscale isn't connected (Settings → Connections)")
    con = state()
    try:
        row = accounts.get(con, account_id)
    finally:
        con.close()
    if not row:
        raise HTTPException(404, "That account no longer exists")
    con = state()
    con.execute(ACCESS_SCHEMA)
    have = con.execute("SELECT accepted_by FROM private_access WHERE account_id=?", (account_id,)).fetchone()
    con.close()
    if have and have["accepted_by"]:
        raise HTTPException(400, f"{row['username']} already has private access")
    try:
        inv = tailnet.create_invite(s, (row["email"] or "").strip() or None)
    except Exception as e:
        raise HTTPException(502, f"Tailscale: {e}")
    con = state()
    con.execute(ACCESS_SCHEMA)
    with con:
        con.execute("INSERT OR REPLACE INTO private_access VALUES (?,?,?,?,NULL)", (account_id, inv["id"], inv["url"], time.time()))
    con.close()
    live._audit(STATE, "private_access.invite", {"username": row["username"]}, "ok")


def _revoke_private_access(account_id, username):
    """When someone's account goes: cancel an unused invite. A share they already accepted can't be
    removed through Tailscale's API, so say who to remove by hand."""
    con = state()
    con.execute(ACCESS_SCHEMA)
    row = con.execute("SELECT * FROM private_access WHERE account_id=?", (account_id,)).fetchone()
    with con:
        con.execute("DELETE FROM private_access WHERE account_id=?", (account_id,))
    con.close()
    s = cfg.source("tailscale")
    if not row or not row["invite_id"] or not tailnet.enabled(s):
        return ""
    try:
        st = tailnet.invite_status(s, row["invite_id"])
        if st and st["accepted"]:
            who = st["by"] or row["accepted_by"] or username
            return (f"{username} had accepted a Tailscale share as {who}. Remove it in Tailscale: Machines → "
                    f"{s['device']} → Share → remove {who}.")
        tailnet.delete_invite(s, row["invite_id"])
    except Exception as e:
        log.warning("couldn't cancel %s's Tailscale invite: %s", username, e)
        return f"Couldn't cancel {username}'s Tailscale invite ({e}). Check Tailscale → Machines → {s['device']} → Share."
    return ""


# ── private: find new scenes and follow studios/performers (admins, PIN unlocked) ──
def _private_admin(request):
    sess = _session(request)
    if not (_owner_identity(sess) and _adult_ok(sess)):
        raise HTTPException(403, "Unlock Private first (admins only)")
    if not (cfg.source("prowlarr") and cfg.source("stash")):
        raise HTTPException(400, "Connect Prowlarr and Stash first")
    return sess


@app.get("/api/private/find/understand")
def api_find_understand(q: str, request: Request):
    _private_admin(request)
    try:
        return {"scenes": adultfind.understand(cfg, q, gay_only=adultfind.prefs(STATE)["gay_only"])}
    except Exception as e:
        raise HTTPException(502, f"StashDB lookup failed: {type(e).__name__}")


@app.post("/api/private/find")
async def api_find(request: Request):
    _private_admin(request)
    body = await request.json()
    q, scene = str(body.get("q") or "").strip()[:200], body.get("scene") if isinstance(body.get("scene"), dict) else None
    if not q and not scene:
        raise HTTPException(400, "Type something to look for")
    try:
        gay = bool(body["gay_only"]) if "gay_only" in body else adultfind.prefs(STATE)["gay_only"]
        return await asyncio.to_thread(adultfind.find, cfg, q, scene, gay)
    except adultfind.httpx.HTTPError as e:
        raise HTTPException(502, f"Prowlarr: {type(e).__name__}")


@app.post("/api/private/find/grab")
async def api_find_grab(request: Request):
    sess = _private_admin(request)
    b = await request.json()
    try:
        await asyncio.to_thread(adultfind.grab, cfg, STATE, sess["account"]["id"], str(b.get("guid") or ""),
                                int(b.get("indexer_id") or 0), str(b.get("title") or ""),
                                b.get("scene") if isinstance(b.get("scene"), dict) else None)
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    live._audit(STATE, "adult_grab", {"by": sess["account"]["username"]}, str(b.get("title") or "")[:200])
    return {"ok": True, "stash_scan": bool((cfg.source("stash") or {}).get("downloads_path"))}


@app.get("/api/private/find/prefs")
def api_find_prefs(request: Request):
    _private_admin(request)
    return adultfind.prefs(STATE)


@app.post("/api/private/find/prefs")
async def api_find_prefs_save(request: Request):
    _private_admin(request)
    return adultfind.set_prefs(STATE, bool((await request.json()).get("gay_only")))


@app.get("/api/private/follows")
def api_follows(request: Request):
    _private_admin(request)
    return {"follows": adultfind.follows(STATE), "wanted": adultfind.wanted_list(STATE)}


@app.get("/api/private/follows/lookup")
def api_follows_lookup(q: str, request: Request):
    _private_admin(request)
    try:
        return adultfind.lookup(cfg, q)
    except Exception as e:
        raise HTTPException(502, f"StashDB lookup failed: {type(e).__name__}: {e}"[:200])


@app.post("/api/private/follows")
async def api_follow_add(request: Request):
    _private_admin(request)
    b = await request.json()
    try:
        adultfind.follow(STATE, str(b.get("kind") or ""), str(b.get("id") or ""), str(b.get("name") or ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    threading.Thread(target=adultfind.check_follows, args=(cfg, STATE, lambda a, p, r: live._audit(STATE, a, p, r)),
                     daemon=True).start()                       # look for its latest scenes right away
    return {"ok": True, "follows": adultfind.follows(STATE)}


@app.post("/api/private/wanted")
async def api_want(request: Request):
    """Get a scene picked in Find: download the best clear match now, or keep looking for it."""
    sess = _private_admin(request)
    scene = (await request.json()).get("scene")
    try:
        adultfind.want(STATE, scene if isinstance(scene, dict) else None, sess["account"]["id"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    threading.Thread(target=adultfind.work_wanted, args=(cfg, STATE, lambda a, p, r: live._audit(STATE, a, p, r)),
                     kwargs={"only": {scene["id"]}}, daemon=True).start()
    return {"ok": True, "wanted": adultfind.wanted_list(STATE)}


@app.delete("/api/private/wanted/{scene_id}")
def api_unwant(scene_id: str, request: Request):
    _private_admin(request)
    adultfind.unwant(STATE, scene_id)
    return {"ok": True, "wanted": adultfind.wanted_list(STATE)}


@app.delete("/api/private/follows/{kind}/{fid}")
def api_follow_remove(kind: str, fid: str, request: Request):
    _private_admin(request)
    adultfind.unfollow(STATE, kind, fid)
    return {"ok": True, "follows": adultfind.follows(STATE)}


@app.get("/api/private-access")
def api_private_access(request: Request):
    """This person's private-network access: none, pending, denied, invited (with the link) or connected."""
    s = cfg.source("tailscale")
    if not tailnet.enabled(s):
        return {"enabled": False}
    acct = _account(request)
    con = state()
    con.execute(ACCESS_SCHEMA)
    con.execute(QUEUE_SCHEMA)
    try:
        row = con.execute("SELECT * FROM private_access WHERE account_id=?", (acct["id"],)).fetchone()
        ask = con.execute("SELECT status, note FROM request_queue WHERE account_id=? AND kind='private_access' "
                          "ORDER BY created DESC LIMIT 1", (acct["id"],)).fetchone()
    finally:
        con.close()
    if row and row["accepted_by"]:
        return {"enabled": True, "state": "connected", "as": row["accepted_by"]}
    if row and row["invite_id"]:
        try:
            st = tailnet.invite_status(s, row["invite_id"])
        except Exception as e:                            # Tailscale unreachable or the token expired: still show the link
            log.warning("Tailscale invite check failed: %s", e)
            st = {"accepted": False, "by": ""}
            if acct["role"] == "admin":
                return {"enabled": True, "state": "invited", "url": row["invite_url"],
                        "problem": "Tailscale didn't answer. Check the token in Connections → Tailscale (it may have expired)."}
        if st and st["accepted"]:
            con = state()
            with con:
                con.execute("UPDATE private_access SET accepted_by=? WHERE account_id=?", (st["by"] or "yes", acct["id"]))
            con.close()
            return {"enabled": True, "state": "connected", "as": st["by"]}
        if st:
            return {"enabled": True, "state": "invited", "url": row["invite_url"]}
    if ask and ask["status"] == "pending":
        return {"enabled": True, "state": "pending"}
    if ask and ask["status"] == "denied" and not row:
        return {"enabled": True, "state": "denied", "note": ask["note"] or ""}
    return {"enabled": True, "state": "none"}


@app.post("/api/private-access")
def api_private_access_ask(request: Request):
    if not tailnet.enabled(cfg.source("tailscale")):
        raise HTTPException(400, "Private access isn't set up on this server")
    acct = _account(request)
    current = api_private_access(request)
    if current["state"] in ("pending", "invited", "connected"):
        return {"ok": True, **current}
    if acct["role"] == "admin":                          # an admin doesn't need to ask anyone
        _do_private_access({}, acct["id"])
        return {"ok": True, **api_private_access(request)}
    return _queue(request, "private_access", f"Private network access for {acct['username']}", {})


_DO = {"screen": _do_screen, "game": _do_game, "book_download": _do_book_download, "wanted": _do_wanted,
       "private_access": _do_private_access}


def _needs_approval(request):
    acct = _account(request)
    return bool(acct) and not accounts.allowed(acct, "can_request")


def _queue(request, kind, title, payload):
    acct = _account(request)
    con = state()
    con.execute(QUEUE_SCHEMA)
    with con:
        cur = con.execute("INSERT INTO request_queue (account_id, kind, title, payload, created, status) VALUES (?,?,?,?,?,'pending')",
                          (acct["id"], kind, title[:200], json.dumps(payload), time.time()))
    con.close()
    live._audit(STATE, "request.queued", {"by": acct["username"], "kind": kind, "title": title}, "pending")
    notify.send(cfg, STATE, "approval_needed", "Request waiting for approval",
                f"{acct['username']} asked for {title}. Approve or deny it in Omnarr (Activity → Requests).", to_admins=True)
    return {"ok": True, "queued": True, "id": cur.lastrowid, "message": "Sent to an admin for approval"}


@app.get("/api/requests")
def api_requests(request: Request):
    """Admins: everything pending + recent decisions. Members: their own."""
    acct = _account(request)
    con = state()
    con.execute(QUEUE_SCHEMA)
    try:
        q = ("SELECT q.*, a.username FROM request_queue q LEFT JOIN accounts a ON a.id=q.account_id")
        if acct["role"] == "admin":
            rows = con.execute(q + " ORDER BY q.status<>'pending', q.created DESC LIMIT 100").fetchall()
        else:
            rows = con.execute(q + " WHERE q.account_id=? ORDER BY q.created DESC LIMIT 50", (acct["id"],)).fetchall()
    finally:
        con.close()
    screens = screenready.mine(STATE, None if acct["role"] == "admin" else acct["id"])
    return {"requests": [{"id": r["id"], "kind": r["kind"], "title": r["title"], "status": r["status"], "by": r["username"],
                          "created": r["created"], "decided_by": r["decided_by"], "decided_at": r["decided_at"],
                          "note": r["note"]} for r in rows],
            "pending": sum(1 for r in rows if r["status"] == "pending"),
            "screens": [{"kind": s["kind"], "title": s["title"], "status": s["status"], "created": s["created"],
                         "ready_at": s["ready_at"], "work_id": s["work_id"], "partial": bool(s["partial"])} for s in screens]}


def _decide(request, rid, approve, note=""):
    me = _account(request)
    if me["role"] != "admin":
        raise HTTPException(403, "Only an admin can do that")
    con = state()
    con.execute(QUEUE_SCHEMA)
    row = con.execute("SELECT * FROM request_queue WHERE id=?", (rid,)).fetchone()
    con.close()
    if not row or row["status"] != "pending":
        raise HTTPException(404, "No pending request with that id")
    status, msg = "denied", note or ""
    if approve:
        try:
            _DO[row["kind"]](json.loads(row["payload"]), row["account_id"])
            status = "approved"
        except HTTPException as e:
            status, msg = "failed", str(e.detail)
    con = state()
    with con:
        con.execute("UPDATE request_queue SET status=?, decided_by=?, decided_at=?, note=? WHERE id=?",
                    (status, me["username"], time.time(), msg[:300], rid))
    con.close()
    live._audit(STATE, f"request.{status}", {"by": me["username"], "title": row["title"]}, status)
    words = {"approved": "was approved and is on its way", "denied": "was declined", "failed": "was approved but couldn't be started"}
    notify.send(cfg, STATE, "request_decided", f"Your request: {row['title']}",
                f"Your request for {row['title']} {words[status]}." + (f" Note: {msg}" if msg else ""), to=[row["account_id"]])
    return {"ok": status != "failed", "status": status, "message": msg}


@app.post("/api/requests/{rid}/approve")
def api_request_approve(rid: int, request: Request):
    return _decide(request, rid, True)


@app.post("/api/requests/{rid}/deny")
async def api_request_deny(rid: int, request: Request):
    body = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
    return _decide(request, rid, False, (body.get("note") or "").strip())


@app.delete("/api/requests/{rid}")
def api_request_cancel(rid: int, request: Request):
    """Withdraw your own pending request (admins can remove any pending one)."""
    me = _account(request)
    con = state()
    con.execute(QUEUE_SCHEMA)
    with con:
        n = con.execute("DELETE FROM request_queue WHERE id=? AND status='pending' AND (account_id=? OR ?)",
                        (rid, me["id"], int(me["role"] == "admin"))).rowcount
    con.close()
    if not n:
        raise HTTPException(404, "No pending request of yours with that id")
    return {"ok": True}


@app.post("/api/wanted/{wid}/search")
def api_wanted_search(wid: int):
    wanted.search_now(STATE, wid)
    threading.Thread(target=_wanted_tick, daemon=True).start()
    return {"ok": True}


@app.delete("/api/wanted/{wid}")
def api_wanted_delete(wid: int):
    wanted.remove(STATE, wid)
    return {"ok": True}


# ── covers (served by us so the browser never needs app credentials) ────────
THUMBS = os.path.join(os.path.dirname(INDEX) or ".", "thumbs")
THUMB_WIDTH = 480
THUMB_MAX_AGE = 7 * 86400          # re-fetch a cached cover weekly (covers do change)


def _cover_original(source, sid, key):
    """Original cover bytes from the owning app, or None."""
    if source == "stash":
        if stash.api_mode(cfg.source("stash")):
            return stash.cover_bytes(cfg, sid)
        p = stash.cover_file(cfg, sid)
    elif source == "komga":
        return komga.cover_bytes(cfg, sid)
    elif source == "calibre":
        p = calibre.cover_file(cfg, sid)
    elif source == "abs":
        if abs_c.api_mode(cfg.source("abs")):
            return abs_c.cover_bytes(cfg, sid)
        p = abs_c.cover_file(cfg, sid)
    elif source == "jellyfin":
        return jellyfin.image(cfg, sid, width=THUMB_WIDTH)[0]
    elif source == "plex":
        from .connectors import plex
        return plex.cover_bytes(cfg, sid, width=THUMB_WIDTH)
    elif source in ("sonarr", "radarr"):
        return arr.poster(cfg, source, sid)
    elif source == "romm":
        con = search.connect(INDEX)
        try:
            r = con.execute("SELECT json_extract(extra,'$.cover_path') FROM editions WHERE unit_key=?", (key,)).fetchone()
        finally:
            con.close()
        return romm.image(cfg, r[0])[0] if r and r[0] else None
    elif source == "custom" or source.startswith("plugin_"):
        con = search.connect(INDEX)
        try:
            r = con.execute("SELECT json_extract(extra,'$.cover_url') FROM editions WHERE unit_key=?", (key,)).fetchone()
        finally:
            con.close()
        return extend.cover_bytes(cfg, source, r[0]) if r and r[0] else None
    else:
        return None
    if p and os.path.exists(p):
        with open(p, "rb") as f:
            return f.read()
    return None


def _thumbnail(data):
    """Shrink to THUMB_WIDTH as JPEG (RomM/ABS originals run 1-2 MB, 2400 px)."""
    from io import BytesIO
    from PIL import Image
    im = Image.open(BytesIO(data))
    im = im.convert("RGB")
    if im.width > THUMB_WIDTH:
        im = im.resize((THUMB_WIDTH, round(im.height * THUMB_WIDTH / im.width)), Image.LANCZOS)
    out = BytesIO()
    im.save(out, "JPEG", quality=82, optimize=True, progressive=True)
    return out.getvalue()


@app.get("/api/cover/{key}")
def api_cover(key: str, request: Request):
    source, _, sid = key.partition(":")
    adult = source == "stash"
    if source == "custom" or source.startswith("plugin_"):        # these can mark single items adult
        con = search.connect(INDEX)
        try:
            r = con.execute("SELECT w.adult FROM editions e JOIN works w ON w.id=e.work_id WHERE e.unit_key=?", (key,)).fetchone()
        finally:
            con.close()
        adult = bool(r and r[0])
    if adult and not _adult_ok(_session(request)):
        raise HTTPException(404, "No cover")          # gate BEFORE the cache, so cached adult covers stay gated
    headers = {"Cache-Control": "private, max-age=3600" if adult else "public, max-age=86400"}
    os.makedirs(THUMBS, exist_ok=True)
    path = os.path.join(THUMBS, hashlib.sha1(key.encode()).hexdigest() + ".jpg")
    try:
        if os.path.exists(path) and os.path.getmtime(path) > time.time() - THUMB_MAX_AGE:
            return FileResponse(path, media_type="image/jpeg", headers=headers)
        data = _cover_original(source, sid, key)
        if data:
            try:
                thumb = _thumbnail(data)
            except Exception as e:                    # odd format: serve the original as-is
                log.debug("thumbnail %s failed: %s", key, e)
                return Response(data, media_type="image/jpeg", headers=headers)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(thumb)
            os.replace(tmp, path)
            return Response(thumb, media_type="image/jpeg", headers=headers)
    except Exception as e:
        log.debug("cover %s failed: %s", key, e)
    raise HTTPException(404, "No cover")


# ── background indexing ──────────────────────────────────────────────────────
def _reindex():
    if not _index_lock.acquire(blocking=False):
        return
    try:
        indexer.run(cfg)
        _index_ready.set()
    except Exception as e:
        _index_ready.clear()
        log.error("index build failed: %s", e, exc_info=True)
    finally:
        _index_lock.release()


def _scheduler():
    every = max(1, int(cfg.get("index.refresh_minutes", 15))) * 60
    while True:
        _reindex()
        time.sleep(every)


_wanted_lock = threading.Lock()


def _wanted_tick():
    if not _wanted_lock.acquire(blocking=False):
        return
    try:
        wanted.tick(cfg, STATE, INDEX)
    except Exception as e:
        log.error("wanted tick failed: %s", e, exc_info=True)
    finally:
        _wanted_lock.release()


def _wanted_loop():
    time.sleep(120)                     # let the first index build finish
    last_harder = 0.0
    while True:
        if _index_ready.is_set() and not _index_lock.locked():
            try:
                counterparts.run(STATE, INDEX, _book_options()["counterparts"], cfg=cfg)
            except Exception:
                log.exception("automatic book requests failed")
        _wanted_tick()                  # cheap when nothing is due: a few DB reads
        try:
            con = state()
            try:
                public = (_setting(con, "public_url") or "").strip()
            finally:
                con.close()
            ready = screenready.tick(cfg, STATE, INDEX, public)  # movie/TV requests that became watchable
            if ready:
                log.info("requests ready to watch: %s", ready)
        except Exception as e:
            log.error("ready check failed: %s", e, exc_info=True)
        try:
            from . import auto4k
            auto4k.run(cfg, STATE, lambda a, p, r: live._audit(STATE, a, p, r))     # big visual movies -> 4K
        except Exception as e:
            log.error("auto 4K failed: %s", e, exc_info=True)
        if time.time() - last_harder > 24 * 3600:     # search harder: once a day, ≤8 titles, each ≤ weekly
            last_harder = time.time()
            try:
                from . import harder
                harder.auto(cfg, STATE, lambda a, p, r: live._audit(STATE, a, p, r))
            except Exception as e:
                log.error("search harder (auto) failed: %s", e, exc_info=True)
        # Check Storyteller more often without speeding up the other jobs.
        for _ in range(3):
            try:
                autoalign.run(cfg, STATE, _book_options()["autoalign"])
            except Exception:
                log.exception("Storyteller auto-alignment failed")
            time.sleep(10 * 60)


def _adult_loop():
    """Followed studios/performers every 6 hours; while downloads are fresh, have Stash pick them up."""
    time.sleep(300)
    last_follow = 0.0
    while True:
        busy = False
        try:
            if _adult_enabled() and cfg.source("stash") and cfg.source("prowlarr"):
                if time.time() - last_follow > 6 * 3600:
                    last_follow = time.time()
                    res = adultfind.check_follows(cfg, STATE, lambda a, p, r: live._audit(STATE, a, p, r))
                    if res.get("new") or res.get("grabbed"):
                        log.info("followed scenes: %s", res)
                if cfg.source("qbittorrent"):
                    try:                                     # dead copies get swapped for another one
                        replaced = stalls.tick(cfg, STATE, lambda a, p, r: live._audit(STATE, a, p, r))
                        if replaced:
                            log.info("stalled private downloads: %s", replaced)
                    except Exception as e:
                        log.error("stalled download check failed: %s", e, exc_info=True)
                busy = adultfind.pending(STATE)
                if busy:
                    adultfind.scan_and_identify(cfg)
                    time.sleep(90)                           # Stash scans in the background
                    if cfg.source("qbittorrent"):
                        tidied = adulttidy.tidy(cfg, STATE, _reindex)
                        if tidied:
                            log.info("tidied downloads: %s", tidied)
                    else:
                        _reindex()                           # new scenes show up now, not at the next 15-minute refresh
        except Exception as e:
            log.error("adult follow loop failed: %s", e, exc_info=True)
        time.sleep(5 * 60 if busy else 15 * 60)


def _startup():
    os.makedirs(os.path.dirname(INDEX) or ".", exist_ok=True)
    threading.Thread(target=_scheduler, name="indexer", daemon=True).start()
    threading.Thread(target=_wanted_loop, name="wanted", daemon=True).start()
    threading.Thread(target=_adult_loop, name="adult-follow", daemon=True).start()


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
