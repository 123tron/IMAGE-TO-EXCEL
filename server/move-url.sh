#!/usr/bin/env bash
# Moves the app to https://deauto.in/Nanopurchase/ (run once as root on the VPS):
#   curl -fsSL https://raw.githubusercontent.com/123tron/IMAGE-TO-EXCEL/main/server/move-url.sh | bash
# The page files stay where they are (auto-update keeps working); only nginx changes:
#   /Nanopurchase/      -> the app page
#   /Nanopurchase/api/  -> the saved-bills API
#   /image-to-excel/... and /nanopurchase -> redirect to /Nanopurchase/
# The old nginx snippet is backed up; if nginx does not accept the new one, the old one is put back.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Please run as root"; exit 1; }
SITE_ROOT="${SITE_ROOT:-/var/www/deauto.in}"
PORT=8085
if [ -d "$SITE_ROOT/image-to-excel" ]; then WEB="$SITE_ROOT/image-to-excel"; else WEB="$SITE_ROOT/home/image-to-excel"; fi
[ -f "$WEB/index.html" ] || { echo "App page not found in $WEB"; exit 1; }
SNIP=/etc/nginx/snippets/image-to-excel-api.conf
[ -f "$SNIP" ] || { echo "$SNIP not found. Run install.sh first."; exit 1; }
grep -rqs "image-to-excel-api.conf" /etc/nginx/ || { echo "nginx does not include $SNIP"; exit 1; }

cp "$SNIP" "$SNIP.bak-$(date +%Y%m%d-%H%M%S)"
OLD=$(cat "$SNIP")
cat > "$SNIP" <<EOF
# Image to Excel, now at /Nanopurchase/ (written by move-url.sh)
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
if nginx -t 2>/tmp/nginx-test.txt; then
  systemctl reload nginx
  echo "Done. Open https://deauto.in/Nanopurchase/"
  echo "Old link https://deauto.in/image-to-excel/ now goes there too."
else
  cat /tmp/nginx-test.txt
  printf '%s\n' "$OLD" > "$SNIP"
  nginx -t && systemctl reload nginx
  echo "nginx did not accept the change, so nothing was changed. Send the lines above to Claude."
  exit 1
fi
