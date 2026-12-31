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


def quota_handler(allowed):
    """Gmail with three messages, listed newest first, that allows some fetches and then reports its quota."""
    fetched = []

    def handler(req):
        if req.url.path == "/token":
            return httpx.Response(200, json={"access_token": "t"})
        if req.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "c"}, {"id": "b"}, {"id": "a"}]})
        if not allowed():
            return httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED", "errors": [{"reason": "rateLimitExceeded"}]}})
        fetched.append(req.url.path[-1])
        return httpx.Response(200, json={"id": fetched[-1], "internalDate": "1798500000000", "payload": {"headers": []}})

    return handler, fetched


def test_quota_is_waited_out(monkeypatch):
    waits, answers = [], iter([True, False, False, True, True])
    monkeypatch.setattr("parcelmap.gmail.time.sleep", waits.append)
    handler, fetched = quota_handler(lambda: next(answers))
    g, store = setup(handler)
    g.sync_all()
    assert fetched == ["a", "b", "c"] and waits == [15, 30]
    box = store.one("SELECT last_sync, error FROM mailboxes")
    assert box["last_sync"] and box["error"] is None


def test_progress_survives_a_lasting_quota_error(monkeypatch):
    monkeypatch.setattr("parcelmap.gmail.time.sleep", lambda _: None)
    fetched = []
    handler, fetched = quota_handler(lambda: len(fetched) < limit)
    limit = 1
    g, store = setup(handler)
    g.sync_all()
    box = store.one("SELECT last_sync, error FROM mailboxes")
    assert box["last_sync"] is None and "limiting" in box["error"]
    limit = 9
    g.sync_all()
    assert fetched == ["a", "b", "c"]
    assert store.one("SELECT error FROM mailboxes")["error"] is None


def test_other_403_is_not_retried(monkeypatch):
    monkeypatch.setattr("parcelmap.gmail.time.sleep", lambda _: 1 / 0)
    g, store = setup(lambda req: httpx.Response(200, json={"access_token": "t"}) if req.url.path == "/token" else
                     httpx.Response(403, json={"error": {"errors": [{"reason": "insufficientPermissions"}]}}))  # fmt: skip
    g.sync_all()
    assert "HTTPStatusError" in store.one("SELECT error FROM mailboxes")["error"]
