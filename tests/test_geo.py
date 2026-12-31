import pytest

from parcelmap.geo import locate


@pytest.mark.parametrize("text,lat,lon", [
    ("SHENZHEN, CN", 22.5, 114.1), ("深圳市", 22.5, 114.1), ("Yiwu", 29.3, 120.1), ("Hong Kong", 22.3, 114.2),
    ("CHICAGO IL DISTRIBUTION CENTER", 41.9, -87.7), ("ISC CHICAGO IL(USPS)", 41.9, -87.7), ("NILES, IL, US 60714", 42.0, -87.8),
    ("LOS ANGELES, CA", 34.1, -118.2), ("TORONTO, CA", 43.7, -79.4), ("JFK", 40.7, -74.0), ("Liege, BE", 50.6, 5.6),
])  # fmt: skip
def test_locate(text, lat, lon):
    assert locate(text) == pytest.approx((lat, lon), abs=0.15)


@pytest.mark.parametrize("text", ["", "CN", "weird facility", "Carrier hub 12"])
def test_unknown_place_gets_no_pin(text):
    assert locate(text) is None
