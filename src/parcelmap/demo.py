"""Invented parcels, pushed through the real mail parser and 17TRACK ingester."""

from datetime import UTC, datetime, timedelta

from .mailparse import Mail, parse
from .store import Store, iso
from .track17 import Track17


def seed(store: Store) -> None:
    t0 = datetime.now(UTC)
    ago = lambda **k: t0 - timedelta(**k)  # noqa: E731
    n = 0

    def mail(sender, subject, body, when):
        nonlocal n
        n += 1
        m = Mail(f"demo{n}", sender, subject, when, body)
        store.apply("demo@localhost", m, parse(m))

    def track(number, carrier, status, eta, events, **misc):
        Track17(store, "demo").ingest({"number": number, "track_info": {
            "latest_status": {"status": status}, "latest_event": {"time_utc": iso(events[-1][0])},
            "time_metrics": {"estimated_delivery_date": {"to": iso(t0 + timedelta(days=eta)) if eta is not None else None}},
            "misc_info": misc,
            "tracking": {"providers": [{"provider": {"name": carrier}, "events": [
                {"time_utc": iso(w), "location": loc, "description": d} for w, loc, d in events]}]},
        }})  # fmt: skip

    pad = "\nQuestions about this order? Contact the shop through your account page at any time.\n"
    mail(
        "JLCPCB <noreply@jlcpcb.com>",
        "Your JLCPCB Order Is On Its Way To You",
        "Items are waiting for pick up by Global Standard Direct Line. Tracking\nNumber: YT2600000000000001\n"
        "Items in this shipment：【W2026010100000001】\n sensor-board-gerbers\n 10 pcs" + pad,
        ago(days=9),
    )
    track(
        "YT2600000000000001",
        "YunExpress",
        "InTransit",
        4,
        [
            (ago(days=9), "Shenzhen, CN", "Parcel received at sorting center"),
            (ago(days=8), "Dongguan, CN", "Departed sorting center"),
            (ago(days=6), "Hong Kong", "Handed over to airline"),
            (ago(days=4), "Anchorage, AK, US", "Flight arrived, in transit"),
            (ago(days=2), "Los Angeles, CA, US", "Cleared customs"),
            (ago(days=1), "Salt Lake City, UT, US", "Departed facility"),
        ],
    )
    mail(
        "AliExpress <transaction@notice.aliexpress.com>",
        "Order 8100000000000001: package shipped",
        "Your package has been dispatched.\nOrder number: 8100000000000001\nTracking number: LP00600000000001\n"
        "Items in this shipment\nUSB logic analyzer 24 MHz" + pad,
        ago(days=5),
    )
    track(
        "LP00600000000001",
        "Cainiao",
        "InTransit",
        9,
        [
            (ago(days=5), "Yiwu, CN", "Accepted by carrier"),
            (ago(days=4), "Hangzhou, CN", "Departed sorting center"),
            (ago(days=2), "Liege, BE", "Arrived at transit hub"),
        ],
    )
    mail(
        "DigiKey <orders@t.digikey.com>",
        "DigiKey has shipped a package for invoice 100000001",
        "Your package has shipped!\nSales order number:\n100000002\nUSPS Ground Advantage:\n9200190000000000000016" + pad,
        ago(days=2),
    )
    track(
        "9200190000000000000016",
        "USPS",
        "OutForDelivery",
        0,
        [
            (ago(days=2), "Thief River Falls, MN, US", "Accepted at origin facility"),
            (ago(days=1), "Omaha, NE, US", "Departed facility"),
            (ago(hours=6), "Denver, CO, US", "Out for delivery"),
        ],
    )
    mail(
        "Desk Supply Co <store+1@t.shopifyemail.com>",
        "A shipment from order DS1001 is on the way",
        "Order DS1001\nYour order is on the way\nUPS tracking number: 1Z999AA10123456784\nItems in this shipment\n-----\n"
        "Gas cylinder × 1" + pad,
        ago(days=3),
    )
    track(
        "1Z999AA10123456784",
        "UPS",
        "Exception",
        2,
        [(ago(days=3), "Atlanta, GA, US", "Origin scan"), (ago(days=1), "Louisville, KY, US", "Delayed by severe weather")],
    )
    mail(
        '"Amazon.com" <shipment-tracking@amazon.com>',
        "Shipped 2 items: Coffee, Electronics",
        "Your package was shipped!\nArriving tomorrow\nOrder #\n111-0000000-0000001" + pad * 2,
        ago(hours=9),
    )
    mail(
        "Alibaba <credit@notice.alibaba.com>",
        "The progress of your Trade Assurance order 300000000000000001 has changed",
        "Trade Assurance order 300000000000000001 has changed.\nDelivery date Delivery by 3/16\n"
        "Your product and delivery information\nBrass plug inserts, 50 pcs" + pad,
        ago(days=1),
    )
    mail(
        "Bookshop.org <no-reply@bookshop.org>",
        "Your order was delivered",
        "Order #: R900000001\nShipped Items\nBoard book" + pad,
        ago(days=2),
    )
