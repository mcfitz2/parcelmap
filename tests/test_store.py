import hashlib
import json
from datetime import UTC, datetime, timedelta

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from parcelmap import app as appmod
from parcelmap.carriers import Number
from parcelmap.config import load
from parcelmap.mailparse import Finding, Mail
from parcelmap.store import Store
from parcelmap.track17 import Track17

T0 = datetime(2026, 12, 1, tzinfo=UTC)
YT, LOCAL = "YT2600000000000001", "9200190000000000000016"


class Box:
    def __init__(self):
        self.s, self.n = Store(":memory:"), 0

    def mail(self, day=0, **kw):
        self.n += 1
        kw = {"merchant": "Shop", "status": "in_transit"} | kw
        return self.s.apply("me", Mail(f"m{self.n}", "a", "s", T0 + timedelta(days=day)), [Finding(**kw)])[0]

    def all(self):
        return self.s.rows("SELECT * FROM packages ORDER BY id")


def test_same_number_from_two_senders_is_one_parcel():
    b = Box()
    b.mail(number=Number(YT), orders=["W1"])
    b.mail(day=8, merchant="PayPal", number=Number(YT), status="delivered")
    (p,) = b.all()
    assert p["status"] == "delivered" and p["delivered"]


def test_order_then_shipped_then_split_box():
    b = Box()
    b.mail(merchant="Amazon", orders=["1"], status="ordered", title="A, B")
    b.mail(day=1, merchant="Amazon", orders=["1"], title="A")
    b.mail(day=2, merchant="Amazon", orders=["1"], title="B")
    b.mail(day=3, merchant="Amazon", orders=["1"], title="B", status="delivered")
    assert [p["status"] for p in b.all()] == ["in_transit", "delivered"]


def test_two_numbers_on_one_order_are_two_parcels():
    b = Box()
    b.mail(orders=["1"], number=Number(YT))
    b.mail(orders=["1"], number=Number(LOCAL))
    assert len(b.all()) == 2


def test_shop_mail_and_carrier_mail_join():
    b = Box()
    b.mail(merchant="Chewy.com", orders=["77"])
    b.mail(merchant="chewy", number=Number(YT), status="out_for_delivery")
    (p,) = b.all()
    assert (p["number"], p["status"]) == (YT, "out_for_delivery")


def test_same_order_id_at_different_shops_stays_apart():
    b = Box()
    b.mail(merchant="A", orders=["1001"])
    b.mail(merchant="B", orders=["1001"])
    assert len(b.all()) == 2


def test_old_mail_does_not_undo_delivery():
    b = Box()
    b.mail(day=5, number=Number(YT), status="delivered")
    b.mail(day=2, number=Number(YT), status="out_for_delivery")
    b.mail(day=6, number=Number(YT), status="in_transit")
    assert b.all()[0]["status"] == "delivered"


def payload(status="InTransit", **misc):
    return {"number": YT, "track_info": {
        "latest_status": {"status": status}, "latest_event": {"time_utc": "2026-12-05T00:00:00Z"}, "misc_info": misc,
        "tracking": {"providers": [{"provider": {"name": "YunExpress"}, "events": [
            {"time_utc": "2026-12-03T00:00:00Z", "location": "SHENZHEN, CN", "description": "Received"},
            {"time_utc": "2026-12-05T00:00:00Z", "location": "x", "description": "Arrived",
             "address": {"coordinates": {"latitude": "41.8", "longitude": "-87.6"}}}]}]}}}  # fmt: skip


def test_last_mile_number_merges_into_the_parcel():
    b = Box()
    keep = b.mail(number=Number(YT))
    b.mail(merchant="USPS", number=Number(LOCAL), status="out_for_delivery", day=6)
    t = Track17(b.s, "k")
    t.ingest(payload(local_number=LOCAL))
    t.ingest(payload(local_number=LOCAL))
    (p,) = b.all()
    assert p["id"] == keep and p["status"] == "out_for_delivery"
    assert b.s.by_number(LOCAL)["id"] == keep
    route = b.s.summary()[0]["route"]
    assert len(route) == 2 and route[1]["lat"] == 41.8 and 22 < route[0]["lat"] < 23


def test_registration_skips_delivered_and_amazon(monkeypatch):
    b = Box()
    b.mail(number=Number(YT, 190008))
    b.mail(number=Number(LOCAL), status="delivered", merchant="B")
    b.mail(number=Number("TBA000000000001", amazon=True), merchant="Amazon")
    t, sent = Track17(b.s, "k"), []
    monkeypatch.setattr(t, "_post", lambda path, body: sent.append(body) or {"accepted": [], "rejected": [
        {"number": YT, "error": {"code": -1, "message": "Carrier cannot be detected."}}]})  # fmt: skip
    t.register_pending()
    t.register_pending()
    assert sent == [[{"number": YT, "carrier": 190008}]]
    assert b.all()[0]["tracking"] == "rejected"


def client(tmp_path):
    cfg = load({"BASE_URL": "https://parcels.test", "SECRET_KEY": Fernet.generate_key().decode(), "GOOGLE_CLIENT_ID": "id",
                "GOOGLE_CLIENT_SECRET": "s", "ALLOWED_EMAILS": "Me@example.com", "TRACK17_KEY": "key"})  # fmt: skip
    store = Store(str(tmp_path / "x.db"))
    return TestClient(
        appmod.create_app(cfg, store, start_worker=False), base_url="https://parcels.test", follow_redirects=False
    ), store


def test_everything_private_needs_sign_in(tmp_path):
    c, _ = client(tmp_path)
    h = {"X-Parcelmap": "1"}
    assert c.get("/api/state").status_code == 401
    assert c.get("/api/packages/1").status_code == 401
    assert c.post("/api/packages", json={"number": YT}, headers=h).status_code == 401
    assert c.delete("/api/packages/1", headers=h).status_code == 401
    assert c.post("/api/sync", headers=h).status_code == 401
    assert c.get("/auth/gmail").status_code == 401
    assert c.get("/docs").status_code == c.get("/openapi.json").status_code == c.get("/metrics").status_code == 404
    assert c.get("/healthz").status_code == 200
    # Google links to it, so it must open without an account.
    assert "Limited Use" in c.get("/privacy").text
    assert c.get("/", headers={"Host": "evil.test"}).status_code == 400


def sign_in(c, monkeypatch, email, **override):
    import base64
    import time
    from urllib.parse import parse_qs, urlparse

    q = parse_qs(urlparse(c.get("/auth/login").headers["location"]).query)
    claims = {"iss": "https://accounts.google.com", "aud": "id", "exp": time.time() + 60, "nonce": q["nonce"][0],
              "email": email, "email_verified": True} | override  # fmt: skip
    token = "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode() + ".s"

    class R:
        status_code = 200

        def json(self):
            return {"id_token": token, "scope": "openid email"}

    monkeypatch.setattr(appmod.httpx, "post", lambda *a, **k: R())
    return c.get("/auth/callback", params={"state": q["state"][0], "code": "c"}).headers["location"]


def test_sign_in_allowlist_and_csrf(tmp_path, monkeypatch):
    c, _ = client(tmp_path)
    assert c.get("/auth/callback", params={"state": "x", "code": "c"}).headers["location"] == "/?error=expired"
    assert "not_allowed" in sign_in(c, monkeypatch, "other@example.com")
    assert "not_allowed" in sign_in(c, monkeypatch, "me@example.com", nonce="wrong")
    assert "not_allowed" in sign_in(c, monkeypatch, "me@example.com", aud="other-app")
    assert "not_allowed" in sign_in(c, monkeypatch, "me@example.com", email_verified=False)
    assert c.get("/api/state").status_code == 401
    assert sign_in(c, monkeypatch, "me@example.com") == "/"
    assert c.get("/api/state").json()["user"] == "me@example.com"
    assert c.post("/api/packages", json={"number": YT}).status_code == 403  # no custom header
    assert c.post("/api/packages", json={"number": YT}, headers={"X-Parcelmap": "1"}).status_code == 200


def test_webhook_signature(tmp_path):
    c, store = client(tmp_path)
    store.apply("me", Mail("m", "a", "s", T0), [Finding("Shop", "in_transit", Number(YT))])
    body = json.dumps({"event": "TRACKING_UPDATED", "data": payload("Delivered")}).encode()
    assert c.post("/webhooks/17track", content=body, headers={"sign": "0" * 64}).status_code == 401
    assert c.post("/webhooks/17track", content=body).status_code == 401
    good = hashlib.sha256(body + b"/key").hexdigest()
    assert c.post("/webhooks/17track", content=body, headers={"sign": good}).status_code == 200
    assert store.summary()[0]["status"] == "delivered"


def test_demo_refuses_public_url():
    import pytest

    with pytest.raises(SystemExit):
        load({"DEMO": "1", "BASE_URL": "https://parcels.test"})


def test_amazon_box_with_several_orders():
    b = Box()
    b.mail(merchant="Amazon", orders=["1"], status="ordered", title="Chargers")
    b.mail(merchant="Amazon", orders=["2"], status="ordered", title="Electronics")
    b.mail(merchant="Amazon", orders=["3"], status="ordered", title="Electronics")
    # The mails cite one order each, and not the same one.
    b.mail(day=1, merchant="Amazon", orders=["2"], title="Chargers, Electronics")
    b.mail(day=2, merchant="Amazon", orders=["1"], title="Chargers, Electronics", status="delivered")
    assert [(p["title"], p["status"]) for p in b.all()] == [("Chargers, Electronics", "delivered"), ("Electronics", "ordered")]


def test_amazon_mail_citing_all_orders_leaves_none_waiting():
    b = Box()
    b.mail(merchant="Amazon", orders=["1"], status="ordered", title="Fasteners")
    b.mail(merchant="Amazon", orders=["2"], status="ordered", title="Electrical")
    b.mail(day=1, merchant="Amazon", orders=["1", "2"], title="Paint, Tape, and more")
    (p,) = b.all()
    assert p["status"] == "in_transit"
