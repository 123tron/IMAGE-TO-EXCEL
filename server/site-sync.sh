#!/usr/bin/env bash
# Keeps the deauto.in website in step with the GitHub repo 123tron/deauto-webpage (branch main).
# Runs every 2 minutes (systemd timer deauto-site-sync.timer). Only files that already exist on the
# server are replaced (matched by name/path), and every replaced file is backed up first.
set -euo pipefail
SITE_ROOT="${SITE_ROOT:-/var/www/deauto.in}"
CLONE=/opt/deauto-webpage
SUB=deautowebpage_zip
STATE=/var/lib/deauto-site-sync/last-sha
mkdir -p "$(dirname "$STATE")"
# only one copy at a time (the timer and a manual run must not fetch together)
exec 9>/var/lib/deauto-site-sync/lock
flock -w 120 9 || { echo "another sync is still running"; exit 0; }

git -C "$CLONE" fetch -q --depth 1 origin main
git -C "$CLONE" reset -q --hard origin/main
SHA=$(git -C "$CLONE" rev-parse HEAD)
[ "$SHA" = "$(cat "$STATE" 2>/dev/null || true)" ] && [ "${1:-}" != "--force" ] && exit 0

SRC="$CLONE/$SUB"
BK="/root/site-backups/$(date +%Y%m%d-%H%M%S)"
changed=0; missing=()
while IFS= read -r -d '' f; do
  rel=${f#"$SRC/"}
  targets=()
  if [ "$rel" = "index.html" ]; then
    [ -f "$SITE_ROOT/home/index.html" ] && targets+=("$SITE_ROOT/home/index.html")
  else
    while IFS= read -r -d '' t; do targets+=("$t"); done < <(find "$SITE_ROOT" -type f -path "*/$rel" -not -path "*/image-to-excel/*" -print0)
  fi
  if [ ${#targets[@]} -eq 0 ]; then missing+=("$rel"); continue; fi
  for t in "${targets[@]}"; do
    cmp -s "$f" "$t" && continue
    mkdir -p "$BK/$(dirname "${t#"$SITE_ROOT/"}")"
    cp -p "$t" "$BK/${t#"$SITE_ROOT/"}"
    install -m 644 "$f" "$t"
    echo "updated ${t#"$SITE_ROOT/"}"
    changed=$((changed + 1))
  done
done < <(find "$SRC" -type f -print0)

echo "$SHA" > "$STATE"
echo "Synced $SHA: $changed file(s) updated"; [ "$changed" -gt 0 ] && echo "Backups of the old files: $BK"
[ ${#missing[@]} -gt 0 ] && printf 'Not on the server (skipped): %s\n' "${missing[@]}"
exit 0
