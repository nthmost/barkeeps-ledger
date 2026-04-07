#!/usr/bin/env python3
"""
One-shot backfill: parse last 24h from Apache logs and populate the DB.
Run directly on the server: python3 /home/nthmost/bar/backfill.py
"""

import gzip
import json
import re
import sqlite3
import time
import tomllib
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

with open(Path(__file__).parent / "config.toml", "rb") as _f:
    _cfg = tomllib.load(_f)
SITES = _cfg.get("sites", {})
APPS  = _cfg.get("apps", {})

DB_PATH = Path("/var/lib/ledger/ledger.db")
CUTOFF  = int(time.time()) - (30 * 86400)

# Combine SITES with any full-domain app logs not already covered.
ALL_SITES = dict(SITES)
for cfg in APPS.values():
    if "url_prefix" not in cfg and cfg["site"] not in ALL_SITES:
        ALL_SITES[cfg["site"]] = cfg["log"]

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
_BOT_RE = re.compile(
    r'bot|crawler|spider|slurp|curl|wget|python-requests|go-http|'
    r'facebookexternalhit|semrushbot|ahrefsbot|mj12bot|dotbot|'
    r'bingpreview|pingdom|uptimerobot|nagios|monitor|scan|zgrab|'
    r'masscan|nmap|sqlmap|nuclei|headlesschrome',
    re.IGNORECASE,
)
_PRIVATE_RE = re.compile(r'^(127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|::1$|fe80:)')


def parse_line(line, site):
    m = _LOG_RE.match(line.rstrip())
    if not m or m.group('method') != 'GET':
        return None
    if int(m.group('status')) not in (200, 206, 304):
        return None
    url = m.group('url')
    if _ASSET_RE.search(url):
        return None
    if _BOT_RE.search(m.group('ua')):
        return None
    try:
        ts = int(datetime.strptime(m.group('time'), '%d/%b/%Y:%H:%M:%S %z').timestamp())
    except ValueError:
        return None
    if ts < CUTOFF:
        return None
    referer = m.group('referer')
    if referer in ('-', ''):
        referer = 'direct'
    elif re.match(rf'https?://(www\.)?{re.escape(site)}(/|$)', referer):
        referer = 'internal'
    else:
        dm = re.match(r'https?://([^/]+)', referer)
        referer = dm.group(1) if dm else referer
    return {'site': site, 'url': url, 'ip': m.group('ip'), 'referer': referer, 'ts': ts}


def batch_geo(ips):
    """Batch GeoIP via ip-api.com (100 IPs per request)."""
    result = {}
    ips = [ip for ip in ips if not _PRIVATE_RE.match(ip)]
    for i in range(0, len(ips), 100):
        chunk = ips[i:i+100]
        try:
            body = json.dumps([{"query": ip, "fields": "query,status,country,countryCode,city"} for ip in chunk]).encode()
            req = urllib.request.Request('http://ip-api.com/batch', data=body,
                                         headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=10) as resp:
                for entry in json.loads(resp.read()):
                    ip = entry.get('query', '')
                    if entry.get('status') == 'success':
                        result[ip] = (entry.get('countryCode','??'), entry.get('country','Unknown'), entry.get('city',''))
                    else:
                        result[ip] = ('??', 'Unknown', '')
        except Exception as e:
            print(f"  geo batch error: {e}")
            for ip in chunk:
                result[ip] = ('??', 'Unknown', '')
        if i + 100 < len(ips):
            time.sleep(4)  # ip-api.com batch: ~15 req/min free tier
    return result


def read_logs(site, path):
    hits = []
    candidates = [path, path + '.1'] + [f"{path}.{i}.gz" for i in range(2, 31)]
    for f in candidates:
        p = Path(f)
        if not p.exists():
            continue
        opener = gzip.open if str(p).endswith('.gz') else open
        with opener(p, 'rt', errors='replace') as fh:
            for line in fh:
                h = parse_line(line, site)
                if h:
                    hits.append(h)
    return hits


def main():
    # Wipe existing data (only a few minutes old, backfill replaces it cleanly)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM hits")
        conn.execute("PRAGMA journal_mode=WAL")
    print("DB cleared.")

    all_hits = []
    for site, path in ALL_SITES.items():
        hits = read_logs(site, path)
        print(f"  {site}: {len(hits)} hits in last 24h")
        all_hits.extend(hits)

    print(f"\nTotal: {len(all_hits)} hits. Looking up {len(set(h['ip'] for h in all_hits))} unique IPs...")

    unique_ips = list(set(h['ip'] for h in all_hits))
    geo = batch_geo(unique_ips)
    geo.update({ip: ('??', 'Private', '') for ip in unique_ips if _PRIVATE_RE.match(ip)})

    print("Inserting...")
    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany("""
            INSERT INTO hits (ts, site, url, ip, referer, country_code, country_name, city)
            VALUES (:ts, :site, :url, :ip, :referer, :cc, :country, :city)
        """, [
            {**h,
             'cc':      geo.get(h['ip'], ('??','Unknown',''))[0],
             'country': geo.get(h['ip'], ('??','Unknown',''))[1],
             'city':    geo.get(h['ip'], ('??','Unknown',''))[2]}
            for h in all_hits
        ])
    print(f"Done. {len(all_hits)} hits inserted.")


if __name__ == '__main__':
    main()
