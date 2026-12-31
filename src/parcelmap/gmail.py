"""Read-only Gmail polling."""

import base64
import logging
from datetime import UTC, datetime, tzinfo
from zoneinfo import ZoneInfo

import httpx
from cryptography.fernet import Fernet

from .config import Config
from .mailparse import Mail, parse
from .store import Store, now

log = logging.getLogger(__name__)
API = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
# Trash is searched on purpose: shipping mail is often binned once read.
QUERY = (
    'in:anywhere -in:spam -in:sent -in:drafts {tracking shipped shipment dispatched delivered "out for delivery"'
    ' "on its way" "on the way" "arriving" "order confirmed" "order received" subject:ordered "trade assurance" logistics}'
)


class NeedsReconnect(Exception):
    pass


def _body(payload: dict) -> tuple[str, str]:
    plain, html = [], []

    def walk(part):
        data = (part.get("body") or {}).get("data")
        if data and part.get("mimeType") in ("text/plain", "text/html"):
            text = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
            (plain if part["mimeType"] == "text/plain" else html).append(text)
        for child in part.get("parts") or []:
            walk(child)

    walk(payload)
    return "\n".join(plain), "\n".join(html)


def to_mail(msg: dict, tz: tzinfo = UTC) -> Mail:
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    plain, html = _body(msg["payload"])
    return Mail(
        id=msg["id"],
        sender=headers.get("from", ""),
        subject=headers.get("subject", ""),
        date=datetime.fromtimestamp(int(msg["internalDate"]) / 1000, tz),
        plain=plain,
        html=html,
    )


class Gmail:
    def __init__(self, cfg: Config, store: Store):
        self.cfg, self.store = cfg, store
        self.fernet = Fernet(cfg.secret_key.encode())
        self.tz = ZoneInfo(cfg.time_zone)
        self.http = httpx.Client(timeout=30)

    def connect(self, email: str, refresh_token: str) -> None:
        self.store.run(
            "INSERT INTO mailboxes (email, token) VALUES (?,?)"
            " ON CONFLICT(email) DO UPDATE SET token=excluded.token, error=NULL",
            email, self.fernet.encrypt(refresh_token.encode()),
        )  # fmt: skip

    def _access_token(self, encrypted: bytes) -> str:
        r = self.http.post("https://oauth2.googleapis.com/token", data={
            "grant_type": "refresh_token",
            "refresh_token": self.fernet.decrypt(encrypted).decode(),
            "client_id": self.cfg.google_client_id,
            "client_secret": self.cfg.google_client_secret,
        })  # fmt: skip
        if r.status_code == 400 and r.json().get("error") == "invalid_grant":
            raise NeedsReconnect("Google access expired or was revoked. Connect Gmail again.")
        r.raise_for_status()
        return r.json()["access_token"]

    def sync_all(self) -> None:
        for box in self.store.rows("SELECT * FROM mailboxes"):
            try:
                n = self.sync(box)
                self.store.run("UPDATE mailboxes SET last_sync=?, error=NULL WHERE email=?", now(), box["email"])
                log.info("gmail sync ok: %d new messages", n)
            except NeedsReconnect as e:
                self.store.run("UPDATE mailboxes SET error=? WHERE email=?", str(e), box["email"])
                log.warning("gmail needs reconnecting")
            except Exception as e:
                self.store.run(
                    "UPDATE mailboxes SET error=? WHERE email=?", f"Sync failed: {type(e).__name__}", box["email"]
                )
                log.exception("gmail sync failed")

    def sync(self, box: dict) -> int:
        auth = {"Authorization": f"Bearer {self._access_token(box['token'])}"}
        # Overlap a day; the seen table drops what was already handled.
        if box["last_sync"]:
            after = int(datetime.fromisoformat(box["last_sync"]).timestamp()) - 86400
        else:
            after = int(datetime.now(UTC).timestamp()) - self.cfg.backfill_days * 86400
        params = {"q": f"{QUERY} after:{after}", "includeSpamTrash": "true", "maxResults": 500}
        ids: list[str] = []
        while True:
            r = self.http.get(f"{API}/messages", headers=auth, params=params)
            r.raise_for_status()
            page = r.json()
            ids += [m["id"] for m in page.get("messages", [])]
            if not page.get("nextPageToken"):
                break
            params["pageToken"] = page["nextPageToken"]

        seen = {r["message_id"] for r in self.store.rows("SELECT message_id FROM seen WHERE mailbox=?", box["email"])}
        mails = []
        for mid in ids:
            if mid in seen:
                continue
            r = self.http.get(f"{API}/messages/{mid}", headers=auth, params={"format": "full"})
            if r.status_code == 404:  # emptied from Trash in the meantime
                continue
            r.raise_for_status()
            mails.append(to_mail(r.json(), self.tz))
        # Oldest first, so an order exists before its shipping mail arrives.
        for mail in sorted(mails, key=lambda m: m.date):
            try:
                findings = parse(mail)
            except Exception:
                log.exception("could not parse message %s", mail.id)
                findings = []
            self.store.apply(box["email"], mail, findings)
        return len(mails)
