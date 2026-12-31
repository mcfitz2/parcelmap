"""Mail bodies mirror the wording of real senders; every identifier is invented."""

from datetime import UTC, date, datetime

import pytest

from parcelmap.carriers import find_numbers, identify
from parcelmap.mailparse import Mail, parse

SENT = datetime(2026, 12, 28, 18, tzinfo=UTC)
PAD = "\nThis is an automated message, please do not reply. Visit your account page for more about this order.\n"


def one(sender, subject, plain="", html=""):
    found = parse(Mail("m", sender, subject, SENT, plain + PAD if plain else "", html))
    assert len(found) == 1, found
    return found[0]


@pytest.mark.parametrize("token,context,carrier", [
    ("1Z999AA10123456784", "", 100002), ("9200190000000000000016", "", 21051), ("4209999912349200190000000000000016", "", 21051),
    ("YT2600000000000001", "", 190008), ("LP00600000000001", "", 190271), ("4PX3000000000001CN", "", 190094),
    ("RR123456785CN", "", 3011), ("SF1000000000001", "", 100012), ("123456789012", "fedex", 100003),
])  # fmt: skip
def test_identify(token, context, carrier):
    assert identify(token, context).carrier == carrier


@pytest.mark.parametrize("token,context", [
    ("1Z999AA10123456785", ""), ("9200190000000000000017", ""), ("RR123456789CN", ""), ("123456789012", ""), ("123456789013", "fedex"),
])  # fmt: skip
def test_bad_check_digit_or_missing_context(token, context):
    assert identify(token, context) is None


def test_unknown_carrier_accepted_only_when_labelled():
    assert [n.value for n in find_numbers("Tracking number: ZQX00012345678", [])] == ["ZQX00012345678"]
    assert [n.value for n in find_numbers("运单号：ZQX00012345678", [])] == ["ZQX00012345678"]
    assert find_numbers("Reference ZQX00012345678", []) == []


def test_number_from_link():
    assert (
        find_numbers("", ["https://x.test/r?u=https%3A%2F%2Ft.17track.net%2Fen%23nums%3DYT2600000000000001"])[0].carrier
        == 190008
    )


def test_jlcpcb():
    f = one("JLCPCB <noreply@jlcpcb.com>", "Your JLCPCB Order Is On Its Way To You",
            "waiting for pick up by Global Standard Direct Line. Tracking\nNumber: YT2600000000000001\n"
            "Items in this shipment：【W2026010100000001】\n\n   board-gerbers_Y1\n 30 pcs")  # fmt: skip
    assert (f.merchant, f.number.value, f.status, f.title) == (
        "JLCPCB",
        "YT2600000000000001",
        "in_transit",
        "board-gerbers_Y1",
    )
    assert f.orders == ["W2026010100000001"]


def test_paypal_names_the_shop_and_ignores_wrong_carrier():
    f = one(
        "service@paypal.com",
        "Your JLCPCB order was delivered",
        "Carrier: | DHL |\n| Tracking number: | YT2600000000000001 |",
    )
    assert (f.merchant, f.number.carrier, f.status) == ("JLCPCB", 190008, "delivered")


def test_amazon_two_orders_in_one_mail():
    f = one('"Amazon.com" <shipment-tracking@amazon.com>', "Shipped 2 items: Coffee, Tools",
            "Sam, your package was shipped!\nOrdered\nShipped\nOut for delivery\nDelivered\nArriving tomorrow\nOrder #\n"
            "111-0000000-0000001\nTrack package\nhttps://www.amazon.com/progress-tracker/package?orderId=111-0000000-0000002&x=1")  # fmt: skip
    assert (f.number, f.status, f.title, f.eta) == (None, "in_transit", "Coffee, Tools", date(2026, 12, 29))
    assert set(f.orders) == {"111-0000000-0000001", "111-0000000-0000002"}


def test_digikey_number_only_in_html():
    f = one("DigiKey <orders@t.digikey.com>", "DigiKey has shipped a package for invoice 100000001", ".",
            "<style>.x{}</style><p>Your package has shipped!</p><p>USPS Ground Advantage:</p><a href='https://d.test/x'>"
            "<i>9200190000000000000016</i></a>")  # fmt: skip
    assert (f.merchant, f.number.carrier, f.status) == ("DigiKey", 21051, "in_transit")


def test_shopify():
    f = one("Desk Co <store+1@t.shopifyemail.com>", "A shipment from order DS1001 is out for delivery",
            "Order DS1001\nEstimated delivery date: December 30, 2026\nFedEx tracking number: 123456789012\n"
            "Items in this shipment\n----------------------\nGas Cylinder × 1")  # fmt: skip
    assert (f.merchant, f.status, f.title, f.eta) == ("Desk Co", "out_for_delivery", "Gas Cylinder", date(2026, 12, 30))
    assert (f.number.carrier, f.orders) == (100003, ["DS1001"])


def test_fedex_names_the_shipper():
    f = one("FedEx <TrackingUpdates@fedex.com>", "Your shipment is out for delivery today 123456789012",
            "Your shipment from Chewy.com is out for delivery today.\nTracking ID\n123456789012")  # fmt: skip
    assert (f.merchant, f.number.value, f.status) == ("Chewy.com", "123456789012", "out_for_delivery")


def test_ebay_without_number():
    f = one(
        "eBay <ebay@ebay.com>",
        "OUT FOR DELIVERY: Server...",
        "Order number: 25-00000-00001\nEstimated delivery:\nThu, Dec 31\nCarrier:\nUSPS",
    )
    assert (f.number, f.status, f.orders, f.eta) == (None, "out_for_delivery", ["25-00000-00001"], date(2026, 12, 31))


def test_alibaba_order():
    f = one("Alibaba <credit@notice.alibaba.com>", "【Notification】The progress of your Trade Assurance order 300000000000000001 has changed",
            "Trade Assurance order 300000000000000001 has changed.\n| Delivery date Delivery by 3/16 |\n"
            "| Your product and delivery information |\n| [](https://x.test) | Brass plug |")  # fmt: skip
    assert (f.status, f.orders, f.eta) == ("ordered", ["300000000000000001"], date(2027, 3, 16))


@pytest.mark.parametrize("sender,subject,body", [
    ("return@amazon.com", "Return request confirmed for Multimeter", "Order 111-0000000-0000001"),
    ("DoorDash <no-reply@doordash.com>", "Your order is out for delivery", "Order #1234567"),
    ("Shop <news@shop.test>", "Free shipping on everything!", "Order now, delivered fast. Code SAVE20261234"),
    ("AliExpress <x@newarrival.aliexpress.com>", "Great taste! Looking for a remote?", "Take another look"),
    ("Venue <t@tickets.test>", "Order confirmed", "Order number: 12345678"),
])  # fmt: skip
def test_ignored(sender, subject, body):
    assert parse(Mail("m", sender, subject, SENT, body + PAD)) == []


def test_will_be_delivered_is_not_delivered():
    f = one(
        "Shop <a@shop.test>",
        "Your parcel update",
        "Soon to be delivered. Shipped today.\nTracking number: YT2600000000000001",
    )
    assert f.status == "in_transit"


def test_shipping_boilerplate_is_not_a_title():
    from parcelmap.mailparse import _JUNK_TITLE

    for line in ("Shipment ID: AB-C1", "Free return shipping + package protection", "Order number 12", "$3.25", "<https://shop.example/x>"):
        assert _JUNK_TITLE.match(line)
    for line in ("Shipping scale", "Free-standing lamp", "Orderly notebook"):
        assert not _JUNK_TITLE.match(line)
