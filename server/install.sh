#!/usr/bin/env bash
# Image to Excel: install / update on the VPS (run as root).
#   curl -fsSL https://raw.githubusercontent.com/123tron/IMAGE-TO-EXCEL/BRANCH/server/install.sh | bash
# What it does:
#   1. Installs the small storage API (server/app.py) as a systemd service on 127.0.0.1:8085.
#      Saved bills are kept in /var/lib/image-to-excel/bills.json (+ 14 daily backups).
#   2. Puts the latest index.html into the web folder.
#   3. Serves the page at /Nanopurchase/ and forwards /Nanopurchase/api/ to the API (backs up the config, tests it, rolls back on error).
set -euo pipefail

BRANCH="${BRANCH:-view-saved-bills}"
# use the exact latest commit, so GitHub's few-minute cache never gives an old file
SHA=$(curl -fsS -H 'Accept: application/vnd.github.sha' "https://api.github.com/repos/123tron/IMAGE-TO-EXCEL/commits/${BRANCH}" || echo "$BRANCH")
RAW="https://raw.githubusercontent.com/123tron/IMAGE-TO-EXCEL/${SHA}"
SITE_ROOT="${SITE_ROOT:-/var/www/deauto.in}"
PORT=8085

[ "$(id -u)" = 0 ] || { echo "Please run as root"; exit 1; }
say() { printf '\n==> %s\n' "$*"; }

say "Checking python3"
command -v python3 >/dev/null || { apt-get update -qq && apt-get install -y -qq python3; }

say "Installing the API service"
mkdir -p /opt/image-to-excel
curl -fsSL "$RAW/server/app.py" -o /opt/image-to-excel/app.py
cat > /etc/systemd/system/image-to-excel.service <<EOF
[Unit]
Description=Image to Excel saved-bills API
After=network.target

[Service]
ExecStart=/usr/bin/env python3 /opt/image-to-excel/app.py --host 127.0.0.1 --port ${PORT} --data /var/lib/image-to-excel/bills.json
DynamicUser=yes
StateDirectory=image-to-excel
Restart=always

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q image-to-excel
systemctl restart image-to-excel
sleep 1
curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null && echo "API is running"

say "Updating the web page"
if [ -d "$SITE_ROOT/image-to-excel" ]; then WEB="$SITE_ROOT/image-to-excel"; else WEB="$SITE_ROOT/home/image-to-excel"; fi
mkdir -p "$WEB"
[ -f "$WEB/index.html" ] && cp "$WEB/index.html" "$WEB/index.html.bak"
curl -fsSL "$RAW/index.html" -o "$WEB/index.html"
chmod 755 "$WEB"; chmod 644 "$WEB/index.html"
echo "Page: $WEB/index.html"

say "Connecting nginx to the API"
mkdir -p /etc/nginx/snippets
cat > /etc/nginx/snippets/image-to-excel-api.conf <<EOF
# Image to Excel at /Nanopurchase/ (old /image-to-excel/ links redirect there)
location = /Nanopurchase { return 301 /Nanopurchase/; }
location ^~ /Nanopurchase/api/ {
    proxy_pass http://127.0.0.1:${PORT};
    proxy_set_header Host \$host;
    client_max_body_size 50m;
}
location ^~ /Nanopurchase/ {
    alias ${WEB}/;
    index index.html;
    add_header Cache-Control "no-cache";
}
location = /nanopurchase { return 301 /Nanopurchase/; }
location ^~ /nanopurchase/ { return 301 /Nanopurchase/; }
location = /image-to-excel { return 301 /Nanopurchase/; }
location ^~ /image-to-excel/ { return 301 /Nanopurchase/; }
EOF
FILES=$(grep -rlE "server_name[^;]*deauto\.in" /etc/nginx/sites-enabled/ /etc/nginx/conf.d/ 2>/dev/null | sort -u || true)
[ -n "$FILES" ] || { echo "Could not find the nginx config for deauto.in. Nothing changed in nginx."; exit 1; }
BK="/root/nginx-backup-$(date +%Y%m%d-%H%M%S)"; mkdir -p "$BK"
for f in $FILES; do
  real=$(readlink -f "$f"); cp "$real" "$BK/"
  python3 - "$real" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read()
if 'image-to-excel-api.conf' in s:
    sys.exit(0)
s = re.sub(r'(^[ \t]*server_name[^;]*deauto\.in[^;]*;[^\n]*\n)',
           lambda m: m.group(1) + '    include snippets/image-to-excel-api.conf;\n', s, flags=re.M)
open(p, 'w').write(s)
PY
  echo "Updated $real (backup in $BK)"
done
if nginx -t; then
  systemctl reload nginx
  echo "nginx reloaded"
else
  echo "nginx test failed, restoring the old config"
  for f in $FILES; do real=$(readlink -f "$f"); cp "$BK/$(basename "$real")" "$real"; done
  nginx -t && systemctl reload nginx
  exit 1
fi

say "Turning on auto-update (checks GitHub every 2 minutes)"
curl -fsSL "$RAW/server/autoupdate.sh" -o /opt/image-to-excel/autoupdate.sh
chmod 755 /opt/image-to-excel/autoupdate.sh
cat > /etc/systemd/system/image-to-excel-update.service <<EOF
[Unit]
Description=Image to Excel: pull the latest version from GitHub

[Service]
Type=oneshot
Environment=BRANCH=${BRANCH} SITE_ROOT=${SITE_ROOT}
ExecStart=/opt/image-to-excel/autoupdate.sh
EOF
cat > /etc/systemd/system/image-to-excel-update.timer <<EOF
[Unit]
Description=Check GitHub for a new Image to Excel version every 2 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable -q --now image-to-excel-update.timer
if [[ "$SHA" =~ ^[0-9a-f]{40}$ ]]; then mkdir -p /var/lib/image-to-excel-update; echo "$SHA" > /var/lib/image-to-excel-update/last-sha; fi
echo "Auto-update is on. Log: journalctl -u image-to-excel-update"

say "Done"
echo "Open https://deauto.in/Nanopurchase/"
