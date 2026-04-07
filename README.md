# The Barkeep's Ledger

Live website activity monitor for Apache-served sites. Tails access logs in real time, stores hits in SQLite, and serves a dark-themed real-time dashboard.

## What it does

- Tails Apache access logs as they're written, filtering out bots, assets, and non-200 responses
- Stores clean page hits in SQLite with GeoIP resolution (via ip-api.com, no key required)
- Streams new hits to the browser via SSE
- Dashboard shows:
  - **Rankings** — top pages by hits in the selected time window (5m → 28d)
  - **Traffic · 24h** — hourly sparkline of hit rate (last 24 hours, fixed window)
  - **Origins** — visitor countries, filtered to selected page if one is clicked
  - **Cities** — city-level breakdown, same filtering
  - **Referred By** — referrer sources for the selected page
  - **Readers** — individual IPs for the selected page, clickable for traceroute
  - **Apps bar** — distinct active users for tracked web apps
  - **Ticker** — live feed of incoming hits

## Configuration

Copy `config.example.py` to `config.py` and fill in your sites:

```bash
cp config.example.py config.py
```

**Sites** are tracked by page hits:

```python
SITES = {
    "example.com":   "/var/log/apache2/example.com_access.log",
    "another.com":   "/var/log/apache2/another.com_access.log",
}
```

**Apps** are tracked by distinct active users rather than per-page hit counts. Use `url_prefix` to track a subpath within an existing site's log:

```python
APPS = {
    "myapp.example.com": {
        "log":  "/var/log/apache2/myapp.example.com_access.log",
        "site": "myapp.example.com",
    },
    "myapp-subpath": {
        "log":        "/var/log/apache2/example.com_access.log",
        "site":       "example.com",
        "url_prefix": "/myapp/",
    },
}
```

## Stack

- **FastAPI** + **uvicorn** — API and SSE endpoint
- **SQLite** (WAL mode) — hit storage, 30-day retention
- **ip-api.com** — free GeoIP, no key, 45 req/min (resolved async in background)
- **Apache** — reverse proxy, SSL termination

## Server layout

```
/home/user/ledger/       ← app files (synced from this repo)
  ledger.py
  backfill.py
  config.py              ← your personal config (not committed)
  requirements.txt
  ledger.service
  static/index.html
  venv/

/var/lib/ledger/
  ledger.db              ← SQLite database

/etc/systemd/system/
  ledger.service         ← runs ledger.py on port 8765
```

## First-time deploy

Edit `setup.sh` to set your `HOST` and `DEST`, then:

```bash
bash setup.sh
```

This rsync's the project to the server, creates the virtualenv, sets up `/var/lib/ledger`, installs and starts the systemd service. After it runs, set up Apache:

```bash
# On the server:
certbot certonly --apache -d bar.example.com
sudo cp apache.conf.example /etc/apache2/sites-available/bar.example.com.conf
# Edit the conf file to replace bar.example.com with your domain
sudo a2ensite bar.example.com
sudo a2enmod proxy proxy_http
sudo apache2ctl configtest && sudo systemctl reload apache2
```

## Updating

```bash
rsync -av --exclude venv/ --exclude __pycache__ --exclude config.py . user@host:/home/user/ledger/
ssh user@host sudo systemctl restart ledger
```

## Backfill

After adding a new site or starting with an empty DB, run the backfill to load the last 30 days from existing log files (including rotated `.1` and `.gz` archives):

```bash
ssh user@host
cd /home/user/ledger
./venv/bin/python backfill.py
```

Backfill clears the DB first, then re-inserts everything with batch GeoIP resolution. Takes a few minutes depending on log volume. The live service continues running during backfill — restart it after to pick up fresh tailing positions.

## API endpoints

| Endpoint | Params | Description |
|---|---|---|
| `GET /` | — | Dashboard HTML |
| `GET /stream` | — | SSE stream of live hits |
| `GET /api/rankings` | `window` | Top pages by hits |
| `GET /api/origins` | `window`, `site`, `url` | Visitor countries |
| `GET /api/cities` | `window`, `site`, `url` | Visitor cities |
| `GET /api/hourly` | `site`, `url` | Hits per hour, last 24h |
| `GET /api/active-users` | `window` | Distinct IPs per app |
| `GET /api/referrers` | `window`, `site`, `url` | Referrer sources for a page |
| `GET /api/visitors` | `window`, `site`, `url` | Individual IPs for a page |
| `GET /api/recent` | `n` | Last N hits |
| `GET /api/traceroute` | `ip` | SSE traceroute stream |

`window` is in seconds (default 900). `site`/`url` filter the per-page endpoints to a specific page.
