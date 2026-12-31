# parcelmap

Finds parcels in Gmail, follows them through 17TRACK (3,600+ carriers, including YunExpress, Cainiao, 4PX, Yanwen,
SF, UniUni, GOFO and SpeedX), and draws them on a globe. One container, one SQLite file.

Try it with invented parcels: `DEMO=1 HOME_PLACE="Denver, CO" uv run parcelmap`, then open http://localhost:8080.

## How it works

1. Every 5 minutes it searches Gmail, **including Trash**, and reads messages that look like shipping mail. It stores the
   subject, sender and what it extracted, never the body.
2. Mails about the same parcel are joined by tracking number, then order number, then shop.
3. Each new tracking number is registered with 17TRACK once. Updates arrive by webhook; a 3-hourly poll is the fallback.
4. Scan locations become coordinates from a city list inside the image. No geocoding service is contacted.

What you will not see on the map: Amazon's own deliveries, and shops such as eBay whose mail has no tracking number.
Those parcels show status and arrival date only.

## Set up

### 1. Google OAuth client

In a Google Cloud project (https://console.cloud.google.com):

1. Enable the **Gmail API**.
2. Configure the OAuth consent screen as **External** and add the scopes `openid`, `email` and `gmail.readonly`.
3. Set the publishing status to **In production**. In "Testing", Google expires the Gmail token after 7 days.
   You do not need verification for personal use; Google shows an "unverified app" warning once, when you connect.
4. Create an OAuth client of type **Web application** with this redirect URI:
   `https://<your host>/auth/callback`

### 2. 17TRACK key

Create an account at https://api.17track.net, copy the key, and set the webhook URL (version 2.4) to
`https://<your host>/webhooks/17track`. Without a key the app still works from email alone.

New accounts get 200 registrations once, and each parcel uses one. Settings shows what is left.

### 3. Run

This repository only publishes the image, `ghcr.io/mcfitz2/parcelmap:sha-<commit>`. Run one replica behind HTTPS with
a persistent `/data` that uid 10001 can write. The root filesystem can be read-only if `/tmp` is writable.

| Variable | |
|---|---|
| `BASE_URL` | Public address, `https://...`. Requests for any other host are refused |
| `SECRET_KEY` | Fernet key. Signs sessions and encrypts Gmail refresh tokens |
| `ALLOWED_EMAILS` | Comma-separated Google accounts that may sign in |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | From step 1 |
| `TRACK17_KEY` | From step 2, optional |
| `HOME_PLACE` | City where routes end on the map, optional |
| `TIME_ZONE` | Used to read "arriving tomorrow", default `UTC` |

Generate `SECRET_KEY` with
`python3 -c "import os,base64;print(base64.urlsafe_b64encode(os.urandom(32)).decode())"`.
Port 8080 serves the site and `/healthz`. Port 9090 serves Prometheus metrics; do not publish it.

Then open the site, sign in, and choose **Connect Gmail**.

## Security

The app is built to sit on the public internet and does its own authentication. `/api` needs a Google sign-in by an
account in `ALLOWED_EMAILS`, checked on every request. The webhook needs 17TRACK's signature. Gmail access is read-only.
Everyone on the allowlist sees all parcels.

## Develop

`uv run pytest -q && uv run ruff check`
