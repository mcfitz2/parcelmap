import base64
from datetime import UTC, date, datetime

import httpx
from cryptography.fernet import Fernet

from parcelmap.config import load
from parcelmap.gmail import Gmail
from parcelmap.store import Store


def b64(s):
    return base64.urlsafe_b64encode(s.encode()).rstrip(b"=").decode()


def setup(handler):
    cfg = load({"SECRET_KEY": Fernet.generate_key().decode(), "GOOGLE_CLIENT_ID": "i", "GOOGLE_CLIENT_SECRET": "s",
                "ALLOWED_EMAILS": "me@example.com", "TIME_ZONE": "America/Chicago"})  # fmt: skip
    store = Store(":memory:")
    g = Gmail(cfg, store)
    g.http = httpx.Client(transport=httpx.MockTransport(handler))
    g.connect("me@example.com", "refresh-secret")
    return g, store


def test_sync_reads_trash_once_and_uses_local_dates():
    fetched = []

    def handler(req):
        if req.url.path == "/token":
            assert b"refresh-secret" in req.content
            return httpx.Response(200, json={"access_token": "t"})
        if req.url.path.endswith("/messages"):
            assert req.url.params["includeSpamTrash"] == "true" and "in:anywhere" in req.url.params["q"]
            return httpx.Response(200, json={"messages": [{"id": "a1"}]})
        fetched.append(req.url.path)
        sent = datetime(2026, 12, 29, 2, tzinfo=UTC)  # 8 pm on the 28th in Chicago
        body = "Your package was shipped!\nArriving tomorrow\nOrder #\n111-0000000-0000001\n" + "More about this order. " * 5
        return httpx.Response(200, json={"id": "a1", "internalDate": str(int(sent.timestamp() * 1000)), "payload": {
            "mimeType": "multipart/alternative",
            "headers": [{"name": "From", "value": "Amazon <shipment-tracking@amazon.com>"}, {"name": "Subject", "value": "Shipped: Coffee"}],
            "parts": [{"mimeType": "text/plain", "body": {"data": b64(body)}}]}})  # fmt: skip

    g, store = setup(handler)
    assert b"refresh-secret" not in store.one("SELECT token FROM mailboxes")["token"]
    g.sync_all()
    g.sync_all()
    assert len(fetched) == 1
    (p,) = store.summary()
    assert p["title"] == "Coffee" and p["eta"] == date(2026, 12, 29).isoformat()
    assert store.one("SELECT error FROM mailboxes")["error"] is None


def test_revoked_access_is_reported():
    g, store = setup(lambda req: httpx.Response(400, json={"error": "invalid_grant"}))
    g.sync_all()
    assert "Connect Gmail again" in store.one("SELECT error FROM mailboxes")["error"]
