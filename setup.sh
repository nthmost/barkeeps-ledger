#!/bin/bash
# Deploy and set up The Barkeep's Ledger on the server.
# Run from your local machine: bash bar/setup.sh
set -e

HOST=your.server.com
DEST=/home/user/ledger

echo "==> Syncing files to $HOST:$DEST"
rsync -av --delete \
  --exclude '__pycache__' \
  --exclude '*.pyc' \
  --exclude 'venv/' \
  bar/ $HOST:$DEST/

ssh $HOST bash <<'REMOTE'
set -e

echo "==> Creating virtualenv"
cd /home/user/ledger
python3 -m venv venv
venv/bin/pip install -q --upgrade pip
venv/bin/pip install -q -r requirements.txt

echo "==> Creating /var/lib/ledger"
sudo mkdir -p /var/lib/ledger
sudo chown nthmost:nthmost /var/lib/ledger

echo "==> Checking for GeoIP database"
if [ ! -f /var/lib/GeoIP/GeoLite2-City.mmdb ]; then
  echo ""
  echo "  ** GeoIP database not found at /var/lib/GeoIP/GeoLite2-City.mmdb"
  echo "  ** Download GeoLite2-City.mmdb from https://dev.maxmind.com/geoip/geolite2-free-geolocation-data"
  echo "  ** Then: sudo mkdir -p /var/lib/GeoIP && sudo cp GeoLite2-City.mmdb /var/lib/GeoIP/"
  echo ""
else
  echo "  GeoIP database found."
fi

echo "==> Installing systemd service"
sudo cp /home/nthmost/bar/ledger.service /etc/systemd/system/ledger.service
sudo systemctl daemon-reload
sudo systemctl enable ledger
sudo systemctl restart ledger
sleep 2
sudo systemctl status ledger --no-pager

echo ""
echo "==> Remaining steps:"
echo "  1. certbot certonly --apache -d bar.nthmost.net"
echo "  2. sudo cp /home/nthmost/bar/apache-bar.nthmost.net.conf /etc/apache2/sites-available/"
echo "  3. sudo a2ensite apache-bar.nthmost.net"
echo "  4. sudo a2enmod proxy proxy_http"
echo "  5. sudo apache2ctl configtest && sudo systemctl reload apache2"
REMOTE

echo ""
echo "Done. Check logs: ssh $HOST journalctl -fu ledger"
