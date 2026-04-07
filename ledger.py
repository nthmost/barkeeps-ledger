#!/usr/bin/env python3
"""
The Barkeep's Ledger — live website activity monitor
Tails Apache access logs, parses hits, serves a real-time dashboard.
"""

import asyncio
import json
import re
import sqlite3
import threading
import time
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Optional

import logging
import os
import queue
import urllib.request
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sse_starlette.sse import EventSourceResponse
import uvicorn

# ── Configuration ─────────────────────────────────────────────────────────────
# Sites and apps are defined in config.toml (not committed — see config.example.toml).

with open(Path(__file__).parent / "config.toml", "rb") as _f:
    _cfg = tomllib.load(_f)
SITES = _cfg.get("sites", {})
APPS  = _cfg.get("apps", {})

DB_PATH   = Path("/var/lib/ledger/ledger.db")
STATIC    = Path(__file__).parent / "static"
PORT      = 8765
WINDOW    = 900   # 15-minute default ranking window
MAX_AGE   = 30 * 86400  # prune hits older than 30 days

# ── Bot detection ─────────────────────────────────────────────────────────────

_BOT_RE = re.compile(
    r'bot|crawler|spider|slurp|curl|wget|python-requests|go-http|'
    r'facebookexternalhit|semrushbot|ahrefsbot|mj12bot|dotbot|'
    r'bingpreview|pingdom|uptimerobot|nagios|monitor|scan|zgrab|'
    r'masscan|nmap|sqlmap|nuclei|headlesschrome',
    re.IGNORECASE,
)

def is_bot(ua: str) -> bool:
    return bool(_BOT_RE.search(ua))

# ── Log parser ────────────────────────────────────────────────────────────────

_LOG_RE = re.compile(
    r'(?P<ip>\S+) \S+ \S+ \[(?P<time>[^\]]+)\] '
    r'"(?P<method>\S+) (?P<url>\S+)[^"]*" '
    r'(?P<status>\d+) \S+ '
    r'"(?P<referer>[^"]*)" "(?P<ua>[^"]*)"'
)

_ASSET_RE = re.compile(
    r'\.(css|js|png|jpg|jpeg|gif|ico|svg|woff2?|ttf|eot|map|webp|mp3|mp4|ogg|pdf)(\?|$)',
    re.IGNORECASE,
)

def parse_line(line: str, site: str) -> Optional[dict]:
    m = _LOG_RE.match(line.rstrip())
    if not m:
        return None
    if m.group('method') != 'GET':
        return None
    status = int(m.group('status'))
    if status not in (200, 206, 304):
        return None
    url = m.group('url')
    if _ASSET_RE.search(url):
        return None
    ua = m.group('ua')
    if is_bot(ua):
        return None

    referer = m.group('referer')
    if referer in ('-', ''):
        referer = 'direct'
    elif re.match(rf'https?://(www\.)?{re.escape(site)}(/|$)', referer):
        referer = 'internal'
    else:
        # strip to just the domain
        dm = re.match(r'https?://([^/]+)', referer)
        referer = dm.group(1) if dm else referer

    try:
        ts = int(datetime.strptime(m.group('time'), '%d/%b/%Y:%H:%M:%S %z').timestamp())
    except ValueError:
        ts = int(time.time())

    return {
        'site':    site,
        'url':     url,
        'ip':      m.group('ip'),
        'referer': referer,
        'ts':      ts,
    }

# ── GeoIP via ip-api.com (free, no key, 45 req/min) ──────────────────────────

_geo_cache: dict[str, tuple[str, str, str]] = {}
_geo_lock = threading.Lock()
_GEO_CACHE_MAX = 50_000  # evict oldest ~10% when full
_PRIVATE_RE = re.compile(
    r'^(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|::1$|fe80:)'
)

def geo_lookup(ip: str) -> tuple[str, str, str]:
    """Returns (country_code, country_name, city). Caches per IP."""
    if _PRIVATE_RE.match(ip):
        return ('??', 'Private', '')
    with _geo_lock:
        if ip in _geo_cache:
            return _geo_cache[ip]
    try:
        url = f'http://ip-api.com/json/{ip}?fields=status,country,countryCode,city'
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read())
        if data.get('status') == 'success':
            result = (data.get('countryCode', '??'), data.get('country', 'Unknown'), data.get('city', ''))
        else:
            result = ('??', 'Unknown', '')
    except Exception:
        result = ('??', 'Unknown', '')
    with _geo_lock:
        if len(_geo_cache) >= _GEO_CACHE_MAX:
            # evict oldest 5000 entries
            for k in list(_geo_cache.keys())[:5000]:
                del _geo_cache[k]
        _geo_cache[ip] = result
    return result

# ── Database ──────────────────────────────────────────────────────────────────

def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS hits (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                ts           INTEGER NOT NULL,
                site         TEXT    NOT NULL,
                url          TEXT    NOT NULL,
                ip           TEXT    NOT NULL,
                referer      TEXT,
                country_code TEXT,
                country_name TEXT,
                city         TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ts   ON hits(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_site ON hits(site)")

def insert_hit(hit: dict) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("""
            INSERT INTO hits (ts, site, url, ip, referer, country_code, country_name, city)
            VALUES (:ts, :site, :url, :ip, :referer, :country_code, :country_name, :city)
        """, hit)
        return cur.lastrowid

def prune_old():
    cutoff = int(time.time()) - MAX_AGE
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM hits WHERE ts < ?", (cutoff,))

# ── SSE broadcast ─────────────────────────────────────────────────────────────

_subscribers: list[asyncio.Queue] = []
_subs_lock = threading.Lock()
_loop: Optional[asyncio.AbstractEventLoop] = None

def broadcast(hit: dict):
    if _loop is None:
        return
    with _subs_lock:
        for q in list(_subscribers):
            _loop.call_soon_threadsafe(q.put_nowait, hit)

# ── Geo worker ────────────────────────────────────────────────────────────────
# Hits are inserted immediately with '??' geo. The geo queue resolves IPs
# asynchronously and patches the DB, so the tail is never blocked by HTTP.

_geo_queue: queue.Queue = queue.Queue(maxsize=2000)

def _geo_worker():
    """Background thread: resolve IPs from queue, patch DB rows."""
    while True:
        try:
            row_id, ip = _geo_queue.get(timeout=5)
        except queue.Empty:
            continue
        cc, country, city = geo_lookup(ip)
        if cc == '??':
            continue  # nothing to update
        try:
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    "UPDATE hits SET country_code=?, country_name=?, city=? WHERE id=?",
                    (cc, country, city, row_id)
                )
        except Exception as e:
            logging.warning(f"geo patch failed for row {row_id}: {e}")

# ── Log tail threads ──────────────────────────────────────────────────────────

def tail_site(site: str, path: str):
    """Tail one Apache log file. Inserts hits immediately; geo resolved async."""
    log = Path(path)
    while not log.exists():
        time.sleep(5)
    while True:
        try:
            with open(log, 'r', errors='replace') as f:
                inode = os.fstat(f.fileno()).st_ino
                f.seek(0, 2)
                while True:
                    line = f.readline()
                    if not line:
                        time.sleep(0.4)
                        # Detect log rotation: inode changed or file disappeared
                        try:
                            if os.stat(log).st_ino != inode:
                                logging.info(f"tail_site({site}): rotation detected, reopening")
                                break
                        except FileNotFoundError:
                            break
                        continue
                    hit = parse_line(line, site)
                    if hit is None:
                        continue
                    with _geo_lock:
                        cached = _geo_cache.get(hit['ip'])
                    if cached:
                        hit.update({'country_code': cached[0], 'country_name': cached[1], 'city': cached[2]})
                    else:
                        hit.update({'country_code': '??', 'country_name': '', 'city': ''})
                    row_id = insert_hit(hit)
                    if not cached and not _PRIVATE_RE.match(hit['ip']):
                        try:
                            _geo_queue.put_nowait((row_id, hit['ip']))
                        except queue.Full:
                            pass
                    broadcast(hit)
        except Exception as e:
            logging.error(f"tail_site({site}) error: {e} — restarting in 3s")
            time.sleep(3)

# ── FastAPI ───────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _loop
    _loop = asyncio.get_event_loop()
    init_db()
    threading.Thread(target=_geo_worker, daemon=True).start()
    # Tail each unique log file once (SITES + deduplicated APPS logs)
    app_logs = {cfg["log"]: cfg["site"] for cfg in APPS.values()}
    all_logs = {**{p: s for s, p in SITES.items()}, **app_logs}
    for path, site in all_logs.items():
        threading.Thread(target=tail_site, args=(site, path), daemon=True).start()
    asyncio.get_event_loop().create_task(_pruner())
    yield

app = FastAPI(lifespan=lifespan)

async def _pruner():
    while True:
        await asyncio.sleep(3600)
        prune_old()

@app.get("/stream")
async def stream(request: Request):
    q: asyncio.Queue = asyncio.Queue()
    with _subs_lock:
        _subscribers.append(q)

    async def generator():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    hit = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield {"data": json.dumps(hit)}
                except asyncio.TimeoutError:
                    yield {"data": "ping"}  # keepalive
        finally:
            with _subs_lock:
                if q in _subscribers:
                    _subscribers.remove(q)

    return EventSourceResponse(generator())

@app.get("/api/rankings")
def api_rankings(window: int = WINDOW):
    cutoff = int(time.time()) - window
    # Exclude full-domain apps and URL-prefix apps from rankings
    domain_apps = [cfg["site"] for cfg in APPS.values() if "url_prefix" not in cfg]
    prefix_apps = [(cfg["site"], cfg["url_prefix"]) for cfg in APPS.values() if "url_prefix" in cfg]

    placeholders = ','.join('?' * len(domain_apps)) if domain_apps else "''"
    prefix_clauses = ' '.join(f"AND NOT (site = ? AND url LIKE ?)" for _ in prefix_apps)
    prefix_params = [x for pair in prefix_apps for x in (pair[0], pair[1] + '%')]

    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(f"""
            SELECT site, url, COUNT(*) AS hits
            FROM hits WHERE ts > ? AND site NOT IN ({placeholders}) {prefix_clauses}
            GROUP BY site, url
            ORDER BY hits DESC
            LIMIT 50
        """, (cutoff, *domain_apps, *prefix_params)).fetchall()
    return [{"site": r[0], "url": r[1], "hits": r[2]} for r in rows]

@app.get("/api/active-users")
def api_active_users(window: int = WINDOW):
    cutoff = int(time.time()) - window
    result = {}
    with sqlite3.connect(DB_PATH) as conn:
        for name, cfg in APPS.items():
            if "url_prefix" in cfg:
                row = conn.execute("""
                    SELECT COUNT(DISTINCT ip) FROM hits
                    WHERE ts > ? AND site = ? AND url LIKE ?
                """, (cutoff, cfg["site"], cfg["url_prefix"] + '%')).fetchone()
            else:
                row = conn.execute("""
                    SELECT COUNT(DISTINCT ip) FROM hits
                    WHERE ts > ? AND site = ?
                """, (cutoff, cfg["site"])).fetchone()
            result[name] = row[0] if row else 0
    return result

@app.get("/api/origins")
def api_origins(window: int = WINDOW, site: str = None, url: str = None):
    cutoff = int(time.time()) - window
    with sqlite3.connect(DB_PATH) as conn:
        if site and url:
            rows = conn.execute("""
                SELECT country_code, country_name, COUNT(*) AS hits
                FROM hits WHERE ts > ? AND site = ? AND url = ?
                GROUP BY country_code
                ORDER BY hits DESC
                LIMIT 25
            """, (cutoff, site, url)).fetchall()
        elif site:
            rows = conn.execute("""
                SELECT country_code, country_name, COUNT(*) AS hits
                FROM hits WHERE ts > ? AND site = ?
                GROUP BY country_code
                ORDER BY hits DESC
                LIMIT 25
            """, (cutoff, site)).fetchall()
        else:
            rows = conn.execute("""
                SELECT country_code, country_name, COUNT(*) AS hits
                FROM hits WHERE ts > ?
                GROUP BY country_code
                ORDER BY hits DESC
                LIMIT 25
            """, (cutoff,)).fetchall()
    return [{"code": r[0], "country": r[1], "hits": r[2]} for r in rows]

@app.get("/api/cities")
def api_cities(window: int = WINDOW, site: str = None, url: str = None):
    cutoff = int(time.time()) - window
    with sqlite3.connect(DB_PATH) as conn:
        if site and url:
            rows = conn.execute("""
                SELECT city, country_code, COUNT(*) AS hits
                FROM hits WHERE ts > ? AND site = ? AND url = ? AND city != ''
                GROUP BY city, country_code ORDER BY hits DESC LIMIT 20
            """, (cutoff, site, url)).fetchall()
        elif site:
            rows = conn.execute("""
                SELECT city, country_code, COUNT(*) AS hits
                FROM hits WHERE ts > ? AND site = ? AND city != ''
                GROUP BY city, country_code ORDER BY hits DESC LIMIT 20
            """, (cutoff, site)).fetchall()
        else:
            rows = conn.execute("""
                SELECT city, country_code, COUNT(*) AS hits
                FROM hits WHERE ts > ? AND city != ''
                GROUP BY city, country_code ORDER BY hits DESC LIMIT 20
            """, (cutoff,)).fetchall()
    return [{"city": r[0], "cc": r[1], "hits": r[2]} for r in rows]

@app.get("/api/hourly")
def api_hourly(site: str = None, url: str = None):
    cutoff = int(time.time()) - 86400
    with sqlite3.connect(DB_PATH) as conn:
        if site and url:
            rows = conn.execute("""
                SELECT (ts / 3600) * 3600 AS hour, COUNT(*) AS hits
                FROM hits WHERE ts > ? AND site = ? AND url = ?
                GROUP BY hour ORDER BY hour
            """, (cutoff, site, url)).fetchall()
        elif site:
            rows = conn.execute("""
                SELECT (ts / 3600) * 3600 AS hour, COUNT(*) AS hits
                FROM hits WHERE ts > ? AND site = ?
                GROUP BY hour ORDER BY hour
            """, (cutoff, site)).fetchall()
        else:
            rows = conn.execute("""
                SELECT (ts / 3600) * 3600 AS hour, COUNT(*) AS hits
                FROM hits WHERE ts > ?
                GROUP BY hour ORDER BY hour
            """, (cutoff,)).fetchall()
    return [{"hour": r[0], "hits": r[1]} for r in rows]

@app.get("/api/referrers")
def api_referrers(site: str, url: str, window: int = WINDOW):
    cutoff = int(time.time()) - window
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("""
            SELECT referer, COUNT(*) AS hits
            FROM hits WHERE ts > ? AND site = ? AND url = ?
            GROUP BY referer
            ORDER BY hits DESC
            LIMIT 10
        """, (cutoff, site, url)).fetchall()
    return [{"referer": r[0], "hits": r[1]} for r in rows]

@app.get("/api/visitors")
def api_visitors(site: str, url: str, window: int = WINDOW):
    cutoff = int(time.time()) - window
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("""
            SELECT ip, country_code, country_name, city, COUNT(*) AS hits, MAX(ts) AS last_seen
            FROM hits WHERE ts > ? AND site = ? AND url = ?
            GROUP BY ip ORDER BY last_seen DESC
            LIMIT 25
        """, (cutoff, site, url)).fetchall()
    return [{"ip": r[0], "cc": r[1], "country": r[2], "city": r[3], "hits": r[4], "last_seen": r[5]}
            for r in rows]

@app.get("/api/traceroute")
async def api_traceroute(request: Request, ip: str):
    # Basic sanity check — only allow IPs
    if not re.match(r'^[\d\.a-fA-F:]+$', ip):
        return JSONResponse({"error": "invalid ip"}, status_code=400)

    async def generate():
        proc = await asyncio.create_subprocess_exec(
            'traceroute', '-n', '-q', '1', '-m', '20', '-w', '2', ip,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            while True:
                if await request.is_disconnected():
                    break
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=10)
                if not line:
                    break
                yield {"data": line.decode().rstrip()}
        except asyncio.TimeoutError:
            yield {"data": "* (timed out)"}
        finally:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        yield {"data": "__done__"}

    return EventSourceResponse(generate())

@app.get("/api/recent")
def api_recent(n: int = 60):
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("""
            SELECT ts, site, url, country_code, city, referer
            FROM hits ORDER BY ts DESC LIMIT ?
        """, (n,)).fetchall()
    return [{"ts": r[0], "site": r[1], "url": r[2], "cc": r[3], "city": r[4], "referer": r[5]}
            for r in rows]

@app.get("/")
def index():
    return HTMLResponse((STATIC / "index.html").read_text())

# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run("ledger:app", host="127.0.0.1", port=PORT, reload=False)
