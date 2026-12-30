#!/usr/bin/env bash
# Run once from a reviewed checkout at a specific commit. No periodic git pull.
set -euo pipefail
cd "$(dirname "$0")/.."
server=$(realpath -e incus-server)
[[ "$server" =~ ^/[a-zA-Z0-9_./-]+$ && -d "$server/www" && ! -L "$server/www" ]]
test "$(id -u)" = 0
test "$(git rev-parse HEAD)" = "${1:?expected reviewed commit SHA}"
git diff --quiet HEAD -- scripts deploy
dest=/usr/local/lib/alpine-base-sync
units=/etc/systemd/system
if systemctl is-active --quiet alpine-base-sync.service; then
    echo 'Wait for the current synchronization to finish.' >&2
    exit 1
fi
install -d -o root -g root -m 0755 "$dest"
for file in sync_runman.py sync_streams.py validate-streams.py check-mirror.py; do
    git show "HEAD:scripts/$file" | cmp - "scripts/$file"
    install -o root -g root -m 0644 "scripts/$file" "$dest/$file"
done
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
sed "s|@SERVER@|$server|g" deploy/alpine-base-sync.service > "$work/alpine-base-sync.service"
cp deploy/alpine-base-sync.timer "$work/"
systemd-analyze verify "$work/alpine-base-sync."{service,timer}
install -o root -g root -m 0644 "$work/alpine-base-sync."{service,timer} "$units/"
systemctl daemon-reload
systemctl start alpine-base-sync.service
systemctl enable --now alpine-base-sync.timer
systemctl is-active --quiet alpine-base-sync.timer
