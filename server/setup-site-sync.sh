#!/usr/bin/env bash
# One-time setup on the VPS (run as root). Run it twice:
#   1st run: makes a read-only deploy key and prints it -> add it in GitHub (deauto-webpage > Settings > Deploy keys)
#   2nd run: connects to GitHub, puts the latest website files live, and turns on auto-sync every 2 minutes.
set -euo pipefail
SITE_ROOT="${SITE_ROOT:-/var/www/deauto.in}"
REPO=123tron/deauto-webpage
KEY=/root/.ssh/deauto_webpage_deploy
CLONE=/opt/deauto-webpage
[ "$(id -u)" = 0 ] || { echo "Please run as root"; exit 1; }
say() { printf '\n==> %s\n' "$*"; }
command -v git >/dev/null || { apt-get update -qq && apt-get install -y -qq git; }

mkdir -p /root/.ssh; chmod 700 /root/.ssh
[ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N "" -C "deauto-vps-readonly" -f "$KEY"
if ! grep -q "Host github-deauto-webpage" /root/.ssh/config 2>/dev/null; then
  printf '\nHost github-deauto-webpage\n  HostName github.com\n  User git\n  IdentityFile %s\n  IdentitiesOnly yes\n' "$KEY" >> /root/.ssh/config
  chmod 600 /root/.ssh/config
fi
ssh-keyscan -q github.com >> /root/.ssh/known_hosts 2>/dev/null || true
URL="git@github-deauto-webpage:$REPO.git"

if ! git ls-remote "$URL" >/dev/null 2>&1; then
  say "Step 1 of 2: add this key to GitHub"
  echo "Open https://github.com/$REPO/settings/keys/new"
  echo "Title: deauto VPS   (leave 'Allow write access' OFF)"
  echo "Key (copy the whole line below):"
  echo
  cat "$KEY.pub"
  echo
  echo "Then run the same curl line again."
  say "HTML files on the server now (for reference)"
  find "$SITE_ROOT" -maxdepth 3 -name '*.html' -not -path '*/image-to-excel/*' | sort
  exit 0
fi

say "Step 2 of 2: getting the website from GitHub"
if [ -d "$CLONE/.git" ]; then git -C "$CLONE" fetch -q --depth 1 origin main; git -C "$CLONE" reset -q --hard origin/main
else git clone -q --depth 1 "$URL" "$CLONE"; fi

curl -fsSL "https://raw.githubusercontent.com/123tron/IMAGE-TO-EXCEL/${SYNC_REF:-main}/server/site-sync.sh" -o /opt/deauto-webpage-sync.sh
chmod 755 /opt/deauto-webpage-sync.sh

cat > /etc/systemd/system/deauto-site-sync.service <<EOF
[Unit]
Description=deauto.in: copy the latest website files from GitHub

[Service]
Type=oneshot
Environment=SITE_ROOT=${SITE_ROOT}
ExecStart=/opt/deauto-webpage-sync.sh
EOF
cat > /etc/systemd/system/deauto-site-sync.timer <<EOF
[Unit]
Description=Check GitHub for deauto.in website changes every 2 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload

say "Putting the latest files live"
SITE_ROOT="$SITE_ROOT" /opt/deauto-webpage-sync.sh --force
systemctl enable -q --now deauto-site-sync.timer

say "Done. Website auto-sync is on. Log: journalctl -u deauto-site-sync"
