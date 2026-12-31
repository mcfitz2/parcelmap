import base64
import hashlib
import json
import logging
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode

import httpx
import uvicorn
from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import Counter, Gauge, start_http_server
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import geo
from .carriers import NAMES, identify
from .config import Config, load
from .gmail import SCOPE, Gmail
from .store import Store, now
from .track17 import Track17, valid_signature

log = logging.getLogger("parcelmap")
STATIC = Path(__file__).parent / "static"
MAX_WEBHOOK = 2_000_000
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:"
    " https://tiles.openfreemap.org; connect-src 'self' https://tiles.openfreemap.org; worker-src 'self' blob:;"
    " base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)

LAST_SYNC = Gauge("parcelmap_gmail_last_sync_timestamp_seconds", "Last successful sync of the stalest mailbox")
MAILBOX_ERRORS = Gauge("parcelmap_gmail_mailboxes_failing", "Mailboxes whose last sync failed")
ACTIVE = Gauge("parcelmap_packages_active", "Parcels not delivered yet")
QUOTA = Gauge("parcelmap_17track_quota_remaining", "17TRACK registrations left")
WEBHOOKS = Counter("parcelmap_webhooks_total", "17TRACK webhooks", ["result"])


class Worker(threading.Thread):
    """Reads mail and refreshes tracking, one thing at a time."""

    def __init__(self, cfg: Config, store: Store, gmail: Gmail, tracker: Track17 | None):
        super().__init__(daemon=True, name="worker")
        self.cfg, self.store, self.gmail, self.tracker = cfg, store, gmail, tracker
        self.wake, self.stopping = threading.Event(), False

    def step(self, what: str, fn) -> None:
        try:
            fn()
        except Exception:
            log.exception("%s failed", what)

    def run(self) -> None:
        next_poll = 0.0
        while not self.stopping:
            self.step("gmail", self.gmail.sync_all)
            if self.tracker:
                self.step("register", self.tracker.register_pending)
                if time.monotonic() >= next_poll:
                    self.step("poll", self.tracker.poll)
                    self.step("quota", self.tracker.quota)
                    next_poll = time.monotonic() + self.cfg.track_interval
            self.step("metrics", self.metrics)
            self.wake.wait(self.cfg.gmail_interval)
            self.wake.clear()

    def metrics(self) -> None:
        from datetime import datetime

        boxes = self.store.rows("SELECT last_sync, error FROM mailboxes")
        if synced := [b["last_sync"] for b in boxes if b["last_sync"]]:
            LAST_SYNC.set(datetime.fromisoformat(min(synced)).timestamp())
        MAILBOX_ERRORS.set(sum(b["error"] is not None for b in boxes))
        ACTIVE.set(self.store.one("SELECT count(*) n FROM packages WHERE status!='delivered' AND archived=0")["n"])
        if (q := self.store.get_kv("quota")) and q["remain"] is not None:
            QUOTA.set(q["remain"])


def create_app(cfg: Config, store: Store, start_worker: bool = True) -> FastAPI:
    gmail = None if cfg.demo else Gmail(cfg, store)
    tracker = Track17(store, cfg.track17_key) if cfg.track17_key and not cfg.demo else None
    worker = Worker(cfg, store, gmail, tracker) if gmail else None

    @asynccontextmanager
    async def lifespan(_):
        if worker and start_worker:
            worker.start()
        yield
        if worker:
            worker.stopping = True
            worker.wake.set()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(
        SessionMiddleware,
        secret_key=hashlib.sha256(b"session:" + cfg.secret_key.encode()).hexdigest()
        if cfg.secret_key
        else secrets.token_hex(),
        session_cookie="__Host-parcelmap" if cfg.secure else "parcelmap",
        https_only=cfg.secure,
        same_site="lax",
        max_age=30 * 86400,
    )
    if cfg.secure:

        @app.middleware("http")
        async def host_check(request: Request, call_next):
            # Kubernetes probes use the pod IP, so /healthz answers on any host.
            host = request.headers.get("host", "").split(":")[0]
            if host != cfg.host and request.url.path != "/healthz":
                return Response("unknown host", 400)
            return await call_next(request)
    else:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])

    @app.middleware("http")
    async def headers(request: Request, call_next):
        r = await call_next(request)
        r.headers["Content-Security-Policy"] = CSP
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["Referrer-Policy"] = "no-referrer"
        if cfg.secure:
            r.headers["Strict-Transport-Security"] = "max-age=31536000"
        r.headers["Cache-Control"] = "public, max-age=86400" if "/vendor/" in request.url.path else "no-cache"
        return r

    def user(request: Request) -> str:
        if cfg.demo:
            return "demo@localhost"
        email = request.session.get("email", "")
        # Checked on every request, so removing someone takes effect at once.
        if email not in cfg.allowed_emails:
            raise HTTPException(401, "Sign in first")
        return email

    def writer(request: Request, email: str = Depends(user)) -> str:
        # Other sites cannot set this header without a CORS preflight, which fails.
        if request.headers.get("x-parcelmap") != "1":
            raise HTTPException(403, "Missing request header")
        return email

    # --- Google sign-in and Gmail access ----------------------------------

    def google(request: Request, purpose: str, scope: str, **extra) -> RedirectResponse:
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        request.session["oauth"] = {
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "purpose": purpose,
            "at": time.time(),
        }
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": cfg.google_client_id, "redirect_uri": f"{cfg.base_url}/auth/callback", "response_type": "code",
            "scope": scope, "state": state, "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256",
            **extra,
        }))  # fmt: skip

    @app.get("/auth/login")
    def login(request: Request):
        if cfg.demo:
            return RedirectResponse("/")
        return google(request, "login", "openid email", prompt="select_account")

    @app.get("/auth/gmail")
    def connect_gmail(request: Request, email: str = Depends(user)):
        if cfg.demo:
            return RedirectResponse("/")
        # consent + offline is what makes Google return a refresh token.
        return google(request, "gmail", f"openid email {SCOPE}", access_type="offline", prompt="consent", login_hint=email)

    @app.get("/auth/callback")
    def callback(request: Request, state: str = "", code: str = "", error: str = ""):
        flow = request.session.pop("oauth", None)
        if not flow or time.time() - flow["at"] > 600 or not secrets.compare_digest(state.encode(), flow["state"].encode()):
            return RedirectResponse("/?error=expired")
        if error or not code:
            return RedirectResponse("/?error=declined")
        r = httpx.post("https://oauth2.googleapis.com/token", timeout=20, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": f"{cfg.base_url}/auth/callback",
            "client_id": cfg.google_client_id, "client_secret": cfg.google_client_secret, "code_verifier": flow["verifier"],
        })  # fmt: skip
        if r.status_code != 200:
            log.warning("google token exchange failed: %s", r.status_code)
            return RedirectResponse("/?error=google")
        tokens = r.json()
        # Straight from Google over TLS, so OIDC allows skipping the signature.
        part = tokens["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        email = str(claims.get("email", "")).lower()
        ok = (
            claims.get("iss") in ("https://accounts.google.com", "accounts.google.com")
            and claims.get("aud") == cfg.google_client_id
            and claims.get("exp", 0) > time.time()
            and claims.get("nonce") == flow["nonce"]
            and claims.get("email_verified") is True
        )
        if not ok or email not in cfg.allowed_emails:
            log.warning("sign-in refused")
            return RedirectResponse("/?error=not_allowed")
        if flow["purpose"] == "gmail":
            if request.session.get("email") not in cfg.allowed_emails:
                return RedirectResponse("/?error=expired")
            if SCOPE not in tokens.get("scope", "").split() or not tokens.get("refresh_token"):
                return RedirectResponse("/?error=no_mail_access")
            gmail.connect(email, tokens["refresh_token"])
            worker.wake.set()
        else:
            request.session["email"] = email
        return RedirectResponse("/")

    @app.post("/auth/logout")
    def logout(request: Request, _: str = Depends(writer)):
        request.session.clear()
        return {}

    # --- API ----------------------------------------------------------------

    home = geo.locate(cfg.home_place) if cfg.home_place else None

    @app.get("/api/state")
    def state(email: str = Depends(user)):
        return {
            "user": email,
            "demo": cfg.demo,
            "home": {"label": cfg.home_place, "lat": home[0], "lon": home[1]} if home else None,
            "packages": store.summary(),
            "mailboxes": store.rows("SELECT email, last_sync, error FROM mailboxes"),
            "tracking": bool(tracker) or cfg.demo,
            "quota": store.get_kv("quota"),
            "carriers": NAMES,
        }

    @app.get("/api/packages/{pid}")
    def detail(pid: int, _: str = Depends(user)):
        if not (p := store.detail(pid)):
            raise HTTPException(404, "No such parcel")
        return p

    @app.post("/api/packages")
    def add(_: str = Depends(writer), number: str = Body(...), title: str = Body(""), carrier: int | None = Body(None)):
        number = "".join(number.split()).upper()
        if not (6 <= len(number) <= 40 and number.isascii() and number.replace("-", "").isalnum()):
            raise HTTPException(422, "That does not look like a tracking number")
        if carrier is not None and carrier not in NAMES:
            raise HTTPException(422, "Unknown carrier")
        if found := store.by_number(number):
            store.run("UPDATE packages SET archived=0 WHERE id=?", found["id"])
            return {"id": found["id"]}
        known = identify(number, "fedex dhl")
        value, key = (known.value, carrier or known.carrier) if known else (number, carrier)
        t = now()
        store.run(
            "INSERT OR IGNORE INTO packages (number,carrier,carrier_name,amazon,merchant,title,renamed,status,created,updated)"
            " VALUES (?,?,?,?,'Added by hand',?,?,'in_transit',?,?)",
            value, key, NAMES.get(key), bool(known and known.amazon), title.strip()[:140], bool(title.strip()), t, t,
        )  # fmt: skip
        if worker:
            worker.wake.set()
        return {"id": store.by_number(value)["id"]}

    @app.patch("/api/packages/{pid}")
    def edit(pid: int, changes: dict = Body(...), _: str = Depends(writer)):
        if not store.one("SELECT 1 FROM packages WHERE id=?", pid):
            raise HTTPException(404, "No such parcel")
        if isinstance(title := changes.get("title"), str):
            store.run("UPDATE packages SET title=?, renamed=1 WHERE id=?", title.strip()[:140], pid)
        if isinstance(archived := changes.get("archived"), bool):
            store.run("UPDATE packages SET archived=? WHERE id=?", archived, pid)
        if (carrier := changes.get("carrier")) in NAMES:
            store.run(
                "UPDATE packages SET carrier=?, carrier_name=?, tracking='none', tracking_error=NULL WHERE id=?",
                carrier, NAMES[carrier], pid,
            )  # fmt: skip
            if worker:
                worker.wake.set()
        return {}

    @app.delete("/api/packages/{pid}")
    def delete(pid: int, _: str = Depends(writer)):
        store.run("DELETE FROM packages WHERE id=?", pid)
        return {}

    @app.delete("/api/mailboxes/{email}")
    def disconnect(email: str, _: str = Depends(writer)):
        store.run("DELETE FROM mailboxes WHERE email=?", email)
        return {}

    @app.post("/api/sync")
    def sync(_: str = Depends(writer)):
        if worker:
            worker.wake.set()
        return {}

    # --- 17TRACK webhook: public, authenticated by its signature ------------

    @app.post("/webhooks/17track")
    async def webhook(request: Request):
        if not tracker:
            raise HTTPException(404)
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_WEBHOOK:
                raise HTTPException(413)
        if not valid_signature(body, request.headers.get("sign", ""), cfg.track17_key):
            WEBHOOKS.labels("bad_signature").inc()
            raise HTTPException(401)
        payload = json.loads(body)
        if payload.get("event") == "TRACKING_UPDATED" and isinstance(payload.get("data"), dict):
            tracker.ingest(payload["data"])
        WEBHOOKS.labels("ok").inc()
        return {}

    @app.get("/healthz")
    def healthz():
        store.one("SELECT 1")
        return {"ok": True}

    @app.exception_handler(HTTPException)
    async def http_error(_, e: HTTPException):
        return JSONResponse({"error": e.detail}, e.status_code)

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/privacy")
    def privacy():
        return FileResponse(STATIC / "privacy.html")

    app.mount("/", StaticFiles(directory=STATIC))
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines contain search queries
    cfg = load()
    store = Store(":memory:" if cfg.demo else cfg.db_path)
    if cfg.demo:
        from .demo import seed

        seed(store)
    else:
        start_http_server(cfg.metrics_port)  # own port: never behind the funnel
    uvicorn.run(create_app(cfg, store), host="127.0.0.1" if cfg.demo else "0.0.0.0", port=cfg.port, access_log=False)
