#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 5 ]; then
    echo "Usage: $0 <rootfs-dir> <amd64|arm64> <serial> <openssh-version> <output-dir>" >&2
    exit 2
fi

source "$(dirname -- "$0")/alpine-policy.sh"
ROOTFS=$(realpath "$1")
ARCH=$2
SERIAL=$3
EXPECTED_OPENSSH=$4
OUT=$5

case "$ARCH" in amd64|arm64) ;; *) echo "unsupported architecture: $ARCH" >&2; exit 2 ;; esac
[[ "$SERIAL" =~ ^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$ ]] || { echo "invalid serial: $SERIAL" >&2; exit 2; }
[[ "$EXPECTED_OPENSSH" == "$ALPINE_OPENSSH_FIXED_VERSION" ]] || {
    echo "OpenSSH version argument must match alpine.lock" >&2
    exit 2
}
check_alpine_rootfs "$ROOTFS" "$ARCH"

mkdir -p "$OUT"
OUT=$(realpath "$OUT")
NAME="rootfs-alpine-${ARCH}-${SERIAL}.tar.zst"
[[ ! -e "$OUT/$NAME" && ! -L "$OUT/$NAME" ]] || {
    echo "refusing to replace existing versioned Runman archive: $OUT/$NAME" >&2
    exit 1
}
TMP=$(mktemp "$OUT/.${NAME}.XXXXXXXX")
trap 'rm -f -- "$TMP"' EXIT

tar --numeric-owner --xattrs --xattrs-include='*' -C "$ROOTFS" -cf - . \
    | zstd -q -19 -T0 -f -o "$TMP"
[ -s "$TMP" ] || { echo "Runman rootfs archive is empty" >&2; exit 1; }
chmod 0644 "$TMP"
ln -T -- "$TMP" "$OUT/$NAME"
printf 'Packaged %s (%s bytes) with openssh-server %s\n' \
    "$OUT/$NAME" "$(stat -c %s "$OUT/$NAME")" "$ALPINE_OPENSSH_FIXED_VERSION"
