"""Recognise tracking numbers. Keys are 17TRACK carrier codes.

Numbers with a check digit are validated, so a random order number is not
mistaken for a parcel. A number no pattern knows is still accepted when the
mail labels it ("Tracking number: ..."); 17TRACK then detects the carrier.
"""

import re
from dataclasses import dataclass
from urllib.parse import unquote

NAMES = {
    100002: "UPS", 100003: "FedEx", 21051: "USPS", 100001: "DHL Express", 7047: "DHL eCommerce US",
    7048: "DHL eCommerce Asia", 100049: "OnTrac", 101068: "Veho",
    190008: "YunExpress", 190271: "Cainiao", 190094: "4PX", 190012: "Yanwen", 3011: "China Post",
    3013: "China EMS", 100012: "SF Express", 190072: "SunYou", 190120: "JCEX", 190208: "CNE",
    190002: "Flyt", 190047: "Anjun", 190086: "Wanb Express", 190112: "UBI", 190136: "Equick",
    190284: "Winit", 190205: "Orange Connex", 190157: "YTO Express", 190455: "ZTO Express",
    190175: "ZTO International", 190324: "STO Express", 190442: "J&T Express (CN)",
    191121: "JD Logistics", 100134: "UniUni", 100996: "GOFO", 190844: "SpeedX",
    3041: "Canada Post", 11031: "Royal Mail", 7044: "Deutsche Post", 14044: "PostNL International",
    19131: "Singapore Post",
}  # fmt: skip

UPS, FEDEX, USPS, DHL, CHINA_POST, CHINA_EMS, YANWEN = 100002, 100003, 21051, 100001, 3011, 3013, 190012


@dataclass(frozen=True)
class Number:
    value: str
    carrier: int | None = None  # None: let 17TRACK detect it
    amazon: bool = False


def _ups_ok(n: str) -> bool:
    total = 0
    for i, c in enumerate(n[2:17]):
        d = int(c) if c.isdigit() else (ord(c) - 63) % 10
        total += d * 2 if i % 2 else d
    return n[17].isdigit() and (10 - total % 10) % 10 == int(n[17])


def _usps_ok(n: str) -> bool:
    total = sum(int(c) * (3 if i % 2 == 0 else 1) for i, c in enumerate(reversed(n[:-1])))
    return (10 - total % 10) % 10 == int(n[-1])


def _s10_ok(n: str) -> bool:
    s = 11 - sum(int(c) * w for c, w in zip(n[2:10], (8, 6, 4, 2, 3, 5, 9, 7), strict=True)) % 11
    return {10: 0, 11: 5}.get(s, s) == int(n[10])


def _fedex_ok(n: str) -> bool:
    if len(n) == 12:
        return sum(int(c) * (3, 1, 7)[i % 3] for i, c in enumerate(n[:11])) % 11 % 10 == int(n[11])
    return _usps_ok(n)


def _dhl_ok(n: str) -> bool:
    return int(n[:9]) % 7 == int(n[9])


def _s10_carrier(n: str) -> int | None:
    if n.endswith("CN"):
        return CHINA_EMS if n[0] == "E" else CHINA_POST
    return {"US": USPS, "YP": YANWEN}.get(n[-2:])


# (regex, carrier or function, validator, word that must appear in the mail)
_PATTERNS = [
    (r"1Z[0-9A-Z]{16}", UPS, _ups_ok, None),
    (r"9[1-5](?:[ ]?\d){18}(?:(?:[ ]?\d){2})?", USPS, _usps_ok, None),
    (r"YT\d{16}", 190008, None, None),
    (r"YT\d{13}", 190157, None, None),
    (r"4PX\d{10,16}(?:CN)?", 190094, None, None),
    (r"LP\d{14,18}", 190271, None, None),
    (r"SF\d{12,13}", 100012, None, None),
    (r"UUS[0-9A-Z]{10,20}", 100134, None, None),
    (r"GF[A-Z]{2}\d{10,18}", 100996, None, None),
    (r"SPX[A-Z]{3}\d{10,18}", 190844, None, None),
    (r"[A-Z]{2}\d{9}[A-Z]{2}", _s10_carrier, _s10_ok, None),
    (r"\d{15}|\d{12}", FEDEX, _fedex_ok, "fedex"),
    (r"\d{10}", DHL, _dhl_ok, "dhl"),
]
_COMPILED = [(re.compile(rf"(?<![0-9A-Za-z])(?:{p})(?![0-9A-Za-z])"), c, v, w) for p, c, v, w in _PATTERNS]
_TBA = re.compile(r"(?<![0-9A-Za-z])TBA\d{12}(?![0-9A-Za-z])")

_PARAM = re.compile(
    r"[?&#/](?:trknbr|tracknumbers?|tracknums?|inquirynumber1?|q?tc?_?tlabels1?|tracking[-_]?(?:id|no|num|number|code)"
    r"|nums|mailno(?:list)?|waybill(?:no)?)=([0-9A-Za-z]{8,35})(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_LABELLED = re.compile(
    r"(?:(?:tracking|waybill|logistics|parcel)[ \t]*(?:number|num|no\.?|id|code|#)|运单号码?|物流单号|快递单号)"
    r"(?:[ \t]*\([^)\n]{0,20}\))?[\s:：#*|]*([0-9A-Za-z]{8,35})(?![0-9A-Za-z])",
    re.IGNORECASE,
)


def _plausible(token: str) -> bool:
    return sum(c.isdigit() for c in token) >= 6


def identify(token: str, context: str = "") -> Number | None:
    """Match one whole token against the known formats."""
    token = re.sub(r"\s", "", token).upper()
    if _TBA.fullmatch(token):
        return Number(token, amazon=True)
    if m := re.fullmatch(r"420\d{5}(?:\d{4})?(9[1-5]\d{18,20})", token):
        token = m[1]
    context = context.lower()
    for rx, carrier, valid, word in _COMPILED:
        if rx.fullmatch(token) and (not valid or valid(token)) and (not word or word in context):
            return Number(token, carrier(token) if callable(carrier) else carrier)
    return None


def find_numbers(text: str, links: list[str]) -> list[Number]:
    found: dict[str, Number] = {}
    context = text + " " + " ".join(links)

    def add(token: str, labelled: bool) -> None:
        num = identify(token, context)
        if num is None and labelled and _plausible(token):
            num = Number(token.upper())
        if num:
            found.setdefault(num.value, num)

    for link in links:
        for m in _PARAM.finditer(unquote(link)):
            add(m[1], True)
    for m in _LABELLED.finditer(text):
        add(m[1], True)
    for m in _TBA.finditer(text):
        add(m[0], False)
    lowered = context.lower()
    for rx, _, _, word in _COMPILED:
        if word and word not in lowered:
            continue
        for m in rx.finditer(text):
            add(m[0], False)
    return list(found.values())
