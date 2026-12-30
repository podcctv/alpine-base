#!/usr/bin/env bash
# Offline fixtures. Requires Bash, Python 3, tar and zstd, but neither root nor a container runtime.
set -euo pipefail
cd "$(dirname "$0")"
source ./alpine-policy.sh
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

reject() {
    if "$@" >"$work/error" 2>&1; then
        echo "Unexpected success: $*" >&2
        exit 1
    fi
}
root=$work/root
mkdir -p "$root"/{lib/apk/db,sbin,usr/sbin,etc/{ssh,init.d,runlevels/default}}
for file in sbin/openrc usr/sbin/sshd etc/init.d/sshd; do
    printf '#!/bin/sh\n' > "$root/$file"
    chmod +x "$root/$file"
done
ln -s /etc/init.d/sshd "$root/etc/runlevels/default/sshd"
echo 'Port 22' > "$root/etc/ssh/sshd_config"
echo 'root:!:0:0:99999:7:::' > "$root/etc/shadow"
echo "$ALPINE_VERSION.1" > "$root/etc/alpine-release"
db="$root/lib/apk/db/installed"
archives="$work/archives"
for arch in amd64 arm64; do
    cpu=x86_64
    if [[ $arch == arm64 ]]; then cpu=aarch64; fi
    record=$(printf 'P:openssh-server\nV:%s\nA:%s' "$ALPINE_OPENSSH_FIXED_VERSION" "$cpu")
    printf '%s\n' "$record" > "$db"
    check_alpine_rootfs "$root" "$cpu"
    bash package-runman-rootfs.sh "$root" "$arch" qa "$ALPINE_OPENSSH_FIXED_VERSION" "$archives"
    reject bash package-runman-rootfs.sh "$root" "$arch" qa "$ALPINE_OPENSSH_FIXED_VERSION" "$archives"
    reject bash package-runman-rootfs.sh "$root" "$arch" .. "$ALPINE_OPENSSH_FIXED_VERSION" "$archives"
    touch "$root/etc/ssh/ssh_host_rsa_key"
    reject check_alpine_rootfs "$root" "$arch"
    rm "$root/etc/ssh/ssh_host_rsa_key"
    printf '%s\n\n%s\n' "$record" "$record" > "$db"
    reject check_openssh_db "$db" "$arch"
    printf 'P:openssh-server\nA:%s\n\nP:other\nV:%s\n' "$cpu" "$ALPINE_OPENSSH_FIXED_VERSION" > "$db"
    reject check_openssh_db "$db" "$arch"
    printf 'P:openssh-server\nV:99.0_p1-r9\nA:%s\n' "$cpu" > "$db"
    reject check_alpine_packages "$root" "$arch"
    reject env ALPINE_OPENSSH_FIXED_VERSION=99.0_p1-r9 bash package-runman-rootfs.sh "$root" "$arch" qa2 99.0_p1-r9 "$archives"
done
feed="$work/feed"
generate=(python3 generate-runman-feed.py --input-dir "$archives" --output-dir "$feed" --version "$ALPINE_VERSION" --serial qa)
"${generate[@]}"
python3 validate-runman-feed.py "$feed"
reject python3 validate-runman-feed.py --archive "$archives/rootfs-alpine-arm64-qa.tar.zst" amd64
reject "${generate[@]}" --version 0.0
printf X >> "$feed/rootfs-alpine-arm64-qa.tar.zst"
reject python3 validate-runman-feed.py "$feed"
reject "${generate[@]}"
echo "Alpine package and archive policy tests passed"
