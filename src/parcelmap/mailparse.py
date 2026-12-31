"""Turn one email into zero or more findings. Pure functions, no I/O."""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.utils import parseaddr
from html.parser import HTMLParser

from .carriers import Number, find_numbers

ORDERED, SHIPPED, OUT, DELIVERED, EXCEPTION = "ordered", "in_transit", "out_for_delivery", "delivered", "exception"


@dataclass
class Mail:
    id: str
    sender: str  # raw From header
    subject: str
    date: datetime
    plain: str = ""
    html: str = ""


@dataclass
class Finding:
    merchant: str
    status: str
    number: Number | None = None
    orders: list[str] = field(default_factory=list)
    title: str = ""
    eta: date | None = None


class _Text(HTMLParser):
    BLOCK = {"p", "div", "td", "th", "tr", "table", "br", "li", "h1", "h2", "h3", "h4"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.links: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "title"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")
        if tag == "a" and (href := dict(attrs).get("href")):
            self.links.append(href.strip())

    def handle_endtag(self, tag):
        if tag in ("style", "script", "title"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


_INVISIBLE = re.compile("[\u00ad\u034f\u061c\u200b-\u200f\u2060-\u2064\ufeff]")


def _tidy(text: str) -> str:
    text = _INVISIBLE.sub("", text).replace("\xa0", " ").replace("\r", "")
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", text)).strip()


def html_to_text(html: str) -> tuple[str, list[str]]:
    p = _Text()
    p.feed(html)
    return _tidy("".join(p.out)), p.links


# Mail that looks like a shipment but is not one coming to us.
_IGNORE_SENDER = re.compile(
    r"@(?:[\w.-]+\.)?(?:doordash|ubereats|uber|grubhub|instacart|postmates|seamless|toasttab)\.com|^returns?@", re.IGNORECASE
)
_IGNORE_SUBJECT = re.compile(
    r"\breturn (?:request|label|confirmed)|dropoff confirmed|\brefund|an? \S+ return\b|review your upcoming delivery"
    r"|rate your|how was your|leave (?:a )?(?:review|feedback)|\bcancell?ed\b",
    re.IGNORECASE,
)
_CARRIER_SENDER = re.compile(r"@(?:[\w.-]+\.)?(ups|fedex|usps|dhl|ontrac|uniuni|speedx)\.(?:com|gov|de)", re.IGNORECASE)

_STATUS = [
    (EXCEPTION, r"delivery attempt|unable to deliver|could ?n[o']t deliver|delivery exception|\bdelayed\b|held (?:at|in) customs"),
    (OUT, r"out for delivery|arriv(?:es|ing) today"),
    (DELIVERED, r"(?<!to be )(?<!not )(?<!not been )(?<!be )(?<!when it's )(?<!when it’s )(?<!once )\bdelivered\b"),
    (SHIPPED, r"\bshipped\b|on (?:its|the|it's) way|dispatched|in transit|ready for pick ?up by|label created|shipping confirmation"),
    (ORDERED, r"^ordered\b|order confirm|order (?:received|placed)|order review|thank(?:s| you) for your order|trade assurance order"),
]  # fmt: skip
_STATUS = [(s, re.compile(rx, re.IGNORECASE)) for s, rx in _STATUS]

# A bare order confirmation only becomes a row for shops that post parcels;
# otherwise every ticket and takeaway receipt would.
_ORDER_SENDERS = re.compile(
    r"@(?:[\w.-]+\.)?(?:amazon|ebay|alibaba|aliexpress|jlcpcb|jlc3dp|jlccnc|jlcmc|lcsc|pcbway|digikey|mouser)\.com",
    re.IGNORECASE,
)

_ORDER_PATTERNS = [
    re.compile(r"\b(\d{3}-\d{7}-\d{7})\b"),  # Amazon
    re.compile(r"\b(\d{2}-\d{5}-\d{5})\b"),  # eBay
    re.compile(r"\b(W20\d{14})\b"),  # JLCPCB
]
_ORDER_GENERIC = re.compile(
    r"\border(?:[ \t]*(?:number|num|no\.?|id))?[ \t]*[:#]*[ \t]*[:#]?\s?[ \t]*#?([A-Z]{0,5}-?\d[A-Z0-9-]{3,22})\b",
    re.IGNORECASE,
)
_JUNK_TITLE = re.compile(r"^(?:[-=_|*\s]*|view .*|image|qty.*|quantity.*|×.*|<?https?:.*|[$€£¥]\s?\d.*|(?:shipment|order|tracking) (?:id|number|no)\b.*|free (?:return|shipping).*|\(.*)$", re.IGNORECASE)
_URL = re.compile(r"https?://[^\s<>()\"|]+")


def merchant_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\.(com|org|net|co)\b", "", name.lower()))


def _status(subject: str, text: str) -> str | None:
    for source in (subject, text[:1500]):
        for status, rx in _STATUS:
            if rx.search(source):
                return status
    return None


def _merchant(mail: Mail, text: str) -> str:
    name, addr = parseaddr(mail.sender)
    if addr.lower().endswith("paypal.com"):
        if m := re.search(
            r"your (.{2,60}?) (?:order|package|shipment) (?:was|has|is)\b", mail.subject + "\n" + text, re.IGNORECASE
        ):
            return m[1].strip()
    if _CARRIER_SENDER.search(addr):
        if m := re.search(r"(?:shipment|package|delivery) from ([^\n]{2,60}?) (?:is|has|was|will)\b", text, re.IGNORECASE):
            return m[1].strip()
    if re.search(r"@(?:[\w.-]+\.)?amazon\.", addr, re.IGNORECASE):
        return "Amazon"
    name = name.strip().strip('"')
    if not name or "@" in name:
        name = addr.rpartition("@")[2].removesuffix(".com").rpartition(".")[2].title()
    return name or "Unknown"


def _title(mail: Mail, text: str) -> str:
    s = mail.subject
    if m := re.match(
        r"(?:shipped|delivered|ordered|out for delivery|arriving[^:]*|now arriving[^:]*)\b[^:]*:\s*(.+)", s, re.IGNORECASE
    ):
        return m[1].strip()[:140]
    if m := re.search(r"order confirmed:\s*(.+)", s, re.IGNORECASE):
        return m[1].strip()[:140]
    m = re.search(
        r"(?:items? in (?:this|your) shipment|shipped items|your product and delivery information)[^\n]*\n",
        text,
        re.IGNORECASE,
    )
    if m:
        for line in text[m.end() :].split("\n")[:12]:
            line = line.strip(" |*[]")
            if len(line) > 3 and not _JUNK_TITLE.match(line):
                return re.sub(r"\s*[×x]\s*\d+$", "", line)[:140]
    return ""


_MONTHS = {
    m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)
}
_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_ETA_CUE = re.compile(
    r"(?:arriving|arrives|estimated delivery(?: date)?|scheduled delivery|expected delivery(?: date)?|delivery (?:date|by)|deliver by)"
    r"[\s:|]*(?:date|by|on|delivery by|between)?[\s:|]*([^\n]{3,40})", re.IGNORECASE
)  # fmt: skip


def _eta(text: str, sent: date) -> date | None:
    for m in _ETA_CUE.finditer(text):
        s = m[1].lower()
        if s.startswith("today"):
            return sent
        if s.startswith("tomorrow"):
            return sent + timedelta(days=1)
        month = day = year = None
        if d := re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? (\d{1,2})(?:,? (20\d\d))?", s):
            month, day, year = _MONTHS[d[1]], int(d[2]), d[3]
        elif d := re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(20\d\d|\d\d))?\b", s):
            month, day, year = int(d[1]), int(d[2]), d[3]
        if month:
            try:
                y = int(year) if year else sent.year
                eta = date(y + 2000 if y < 100 else y, month, day)
                if not year and eta < sent - timedelta(days=60):
                    eta = eta.replace(year=eta.year + 1)
                return eta
            except ValueError:
                continue
        for i, name in enumerate(_DAYS):
            if re.match(rf"{name[:3]}", s):
                return sent + timedelta(days=(i - sent.weekday()) % 7)
    return None


def parse(mail: Mail) -> list[Finding]:
    addr = parseaddr(mail.sender)[1]
    if _IGNORE_SENDER.search(addr) or _IGNORE_SUBJECT.search(mail.subject):
        return []

    html_text, links = html_to_text(mail.html) if mail.html else ("", [])
    plain = _tidy(mail.plain)
    text = plain if len(plain) > 80 else html_text
    everything = f"{mail.subject}\n{plain}\n{html_text}"
    links = links + _URL.findall(plain)
    # Numbers inside URLs are only trusted in known query parameters.
    numbers = find_numbers(_URL.sub(" ", everything), links)

    subject_status = _status(mail.subject, "")
    status = subject_status or _status("", text)

    orders: list[str] = []
    haystack = everything + " " + " ".join(links)
    for rx in _ORDER_PATTERNS:
        orders += rx.findall(haystack)
    if not orders:
        orders = [o.upper() for o in _ORDER_GENERIC.findall(_URL.sub(" ", everything))]
    taken = {n.value for n in numbers}
    orders = [o for o in dict.fromkeys(orders) if o not in taken][:8]

    # An order id labelled close to the word "tracking" can match both ways.
    numbers = [n for n in numbers if n.value not in orders]

    merchant = _merchant(mail, text)
    base = dict(merchant=merchant, orders=orders, title=_title(mail, text), eta=_eta(text, mail.date.date()))

    if numbers:
        if status in (None, ORDERED):
            status = SHIPPED
        # A digest listing several parcels says nothing reliable about each.
        if len(numbers) > 1 and _CARRIER_SENDER.search(addr) and not subject_status:
            status = SHIPPED
        return [Finding(number=n, status=status, **base) for n in numbers[:10]]

    # Without a number the subject itself must say what happened.
    if not orders or subject_status is None:
        return []
    if subject_status == ORDERED and not _ORDER_SENDERS.search(addr):
        return []
    return [Finding(status=subject_status, **base)]
