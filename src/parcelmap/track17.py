"""17TRACK v2.4 client. Registering a number costs one quota unit, once.
Status then arrives by webhook; polling the cached result is the fallback."""

import hashlib
import hmac
import logging
import time

import httpx

from .carriers import NAMES
from .mailparse import DELIVERED, EXCEPTION, OUT, SHIPPED
from .store import Store, now

log = logging.getLogger(__name__)
API = "https://api.17track.net/track/v2.4"
ALREADY_REGISTERED = -18019901
STATUS = {
    "InfoReceived": SHIPPED, "InTransit": SHIPPED, "OutForDelivery": OUT, "AvailableForPickup": "pickup",
    "DeliveryFailure": EXCEPTION, "Exception": EXCEPTION, "Delivered": DELIVERED,
}  # fmt: skip


def valid_signature(body: bytes, sign: str, key: str) -> bool:
    want = hashlib.sha256(body + b"/" + key.encode()).hexdigest()
    return hmac.compare_digest(want.encode(), sign.lower().encode())


def _float(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class Track17:
    def __init__(self, store: Store, key: str):
        self.store = store
        self.http = httpx.Client(base_url=API, headers={"17token": key}, timeout=30)

    def _post(self, path: str, body) -> dict:
        time.sleep(0.4)  # 3 requests per second allowed
        r = self.http.post(f"/{path}", json=body)
        r.raise_for_status()
        data = r.json()
        if data.get("code") != 0:
            raise RuntimeError(f"17TRACK {path}: code {data.get('code')} {str(data.get('data'))[:300]}")
        return data["data"]

    def register_pending(self) -> None:
        # Delivered parcels and Amazon's own numbers would only waste quota.
        pending = self.store.rows(
            "SELECT id, number, carrier FROM packages WHERE number IS NOT NULL AND tracking='none' AND amazon=0"
            " AND archived=0 AND status!='delivered' ORDER BY id LIMIT 40"
        )
        if not pending:
            return
        data = self._post("register", [
            {"number": p["number"], **({"carrier": p["carrier"]} if p["carrier"] else {})} for p in pending
        ])  # fmt: skip
        ids = {p["number"]: p["id"] for p in pending}
        for a in data.get("accepted") or []:
            if pid := ids.get(a["number"]):
                self.store.run(
                    "UPDATE packages SET tracking='registered', tracking_error=NULL, carrier=?, carrier_name=? WHERE id=?",
                    a.get("carrier"), NAMES.get(a.get("carrier")), pid,
                )  # fmt: skip
        for r in data.get("rejected") or []:
            if pid := ids.get(r["number"]):
                error = r.get("error") or {}
                known = error.get("code") == ALREADY_REGISTERED
                self.store.run(
                    "UPDATE packages SET tracking=?, tracking_error=? WHERE id=?",
                    "registered" if known else "rejected", None if known else str(error.get("message", "rejected"))[:300], pid,
                )  # fmt: skip

    def poll(self) -> None:
        active = self.store.rows(
            "SELECT number, carrier FROM packages WHERE tracking='registered' AND status!='delivered' AND archived=0"
        )
        for i in range(0, len(active), 40):
            batch = [
                {"number": p["number"], **({"carrier": p["carrier"]} if p["carrier"] else {})} for p in active[i : i + 40]
            ]
            for item in self._post("gettrackinfo", batch).get("accepted") or []:
                self.ingest(item)

    def quota(self) -> None:
        q = self._post("getquota", {})
        self.store.set_kv("quota", {"total": q.get("quota_total"), "remain": q.get("quota_remain")})

    def ingest(self, item: dict) -> None:
        """Store one tracking result, from the webhook or from polling."""
        package = self.store.by_number(str(item.get("number", "")))
        info = item.get("track_info")
        if not package or not info:
            return
        pid = package["id"]
        with self.store.tx():
            latest = 0
            for provider in (info.get("tracking") or {}).get("providers") or []:
                name = (provider.get("provider") or {}).get("name")
                if name and not latest:
                    self.store.run("UPDATE packages SET carrier_name=? WHERE id=?", name[:80], pid)
                for e in provider.get("events") or []:
                    if not (when := e.get("time_utc")):
                        continue
                    latest = max(latest, 1)
                    addr = e.get("address") or {}
                    xy = addr.get("coordinates") or {}
                    place = e.get("location") or ", ".join(
                        v for v in (addr.get("city"), addr.get("state"), addr.get("country")) if v
                    )
                    lat, lon = _float(xy.get("latitude")), _float(xy.get("longitude"))
                    self.store.add_event(
                        pid, when[:19].rstrip("Z") + "Z", e.get("description") or "", place,
                        lat if lon is not None else None, lon if lat is not None else None, addr.get("country"),
                    )  # fmt: skip

            eta = ((info.get("time_metrics") or {}).get("estimated_delivery_date") or {}).get("to")
            if eta:
                self.store.run("UPDATE packages SET eta=? WHERE id=?", eta[:10], pid)
            status = STATUS.get((info.get("latest_status") or {}).get("status"))
            if status:
                when = (info.get("latest_event") or {}).get("time_utc") or now()
                self.store._advance(pid, status, when[:19].rstrip("Z") + "Z")

            # The local post office's number for the same parcel.
            local = (info.get("misc_info") or {}).get("local_number")
            if local and local != package["number"]:
                other = self.store.one("SELECT id FROM packages WHERE number=?", local)
                if other and other["id"] != pid:
                    self.store.merge(pid, other["id"])
                else:
                    self.store.run("INSERT OR IGNORE INTO aliases VALUES (?,?)", local, pid)
