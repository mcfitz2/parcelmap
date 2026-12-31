import os
from dataclasses import dataclass
from urllib.parse import urlparse

LOCAL = {"localhost", "127.0.0.1"}


@dataclass(frozen=True)
class Config:
    base_url: str
    db_path: str
    secret_key: str  # Fernet key: signs sessions, encrypts Gmail refresh tokens
    google_client_id: str
    google_client_secret: str
    allowed_emails: frozenset[str]
    track17_key: str
    home_place: str
    time_zone: str  # "arriving tomorrow" depends on it
    demo: bool
    gmail_interval: int
    track_interval: int
    backfill_days: int
    port: int
    metrics_port: int

    @property
    def secure(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def host(self) -> str:
        return urlparse(self.base_url).hostname or ""


def load(env=os.environ) -> Config:
    c = Config(
        base_url=env.get("BASE_URL", "http://localhost:8080").rstrip("/"),
        db_path=env.get("DB_PATH", "parcelmap.db"),
        secret_key=env.get("SECRET_KEY", ""),
        google_client_id=env.get("GOOGLE_CLIENT_ID", ""),
        google_client_secret=env.get("GOOGLE_CLIENT_SECRET", ""),
        allowed_emails=frozenset(e.strip().lower() for e in env.get("ALLOWED_EMAILS", "").split(",") if e.strip()),
        track17_key=env.get("TRACK17_KEY", ""),
        home_place=env.get("HOME_PLACE", ""),
        time_zone=env.get("TIME_ZONE", "UTC"),
        demo=env.get("DEMO", "") == "1",
        gmail_interval=int(env.get("GMAIL_INTERVAL_SECONDS", "300")),
        track_interval=int(env.get("TRACK_INTERVAL_SECONDS", "10800")),
        backfill_days=int(env.get("BACKFILL_DAYS", "45")),
        port=int(env.get("PORT", "8080")),
        metrics_port=int(env.get("METRICS_PORT", "9090")),
    )
    # Demo mode has no login, so it must never be reachable from elsewhere.
    if c.demo and c.host not in LOCAL:
        raise SystemExit("DEMO=1 only works with a localhost BASE_URL")
    if not c.demo:
        missing = [k for k in ("SECRET_KEY", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "ALLOWED_EMAILS") if not env.get(k)]
        if missing:
            raise SystemExit(f"missing settings: {', '.join(missing)}")
    return c
