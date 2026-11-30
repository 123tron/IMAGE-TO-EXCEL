#!/usr/bin/env bash
# Runs every 2 minutes on the VPS (systemd timer image-to-excel-update.timer).
# If the GitHub branch has a new commit, downloads index.html and app.py from that exact commit and puts them live.
set -euo pipefail
BRANCH="${BRANCH:-view-saved-bills}"
REPO="123tron/IMAGE-TO-EXCEL"
SITE_ROOT="${SITE_ROOT:-/var/www/deauto.in}"
STATE=/var/lib/image-to-excel-update/last-sha
mkdir -p "$(dirname "$STATE")"

SHA=$(curl -fsS --max-time 20 -H 'Accept: application/vnd.github.sha' "https://api.github.com/repos/$REPO/commits/$BRANCH")
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "bad sha: $SHA"; exit 1; }
[ "$SHA" = "$(cat "$STATE" 2>/dev/null || true)" ] && exit 0

RAW="https://raw.githubusercontent.com/$REPO/$SHA"
TMP=$(mktemp -d)
trap 'rm -rf -- "$TMP"' EXIT
curl -fsS --max-time 60 "$RAW/index.html" -o "$TMP/index.html"
curl -fsS --max-time 60 "$RAW/server/app.py" -o "$TMP/app.py"
grep -q '</html>' "$TMP/index.html" || { echo "index.html looks broken, not updating"; exit 1; }
python3 -m py_compile "$TMP/app.py" || { echo "app.py looks broken, not updating"; exit 1; }

if [ -d "$SITE_ROOT/image-to-excel" ]; then WEB="$SITE_ROOT/image-to-excel"; else WEB="$SITE_ROOT/home/image-to-excel"; fi
install -m 644 "$TMP/index.html" "$WEB/index.html"
if ! cmp -s "$TMP/app.py" /opt/image-to-excel/app.py; then
  install -m 755 "$TMP/app.py" /opt/image-to-excel/app.py
  systemctl restart image-to-excel
fi
echo "$SHA" > "$STATE"
echo "Updated to $SHA"
