#!/usr/bin/env bash
# Disposable, loopback-only namespace. Neither passwords nor host keys are packed.
set -euo pipefail
source agent/images/alpine-guard.sh
load_alpine_policy agent/images/alpine.lock
trap 'echo "SSH check failed on line $LINENO" >&2' ERR
ip link set lo up
work=$(mktemp -d)
pid=
cleanup() {
    if [[ -n $pid ]]; then kill "$pid" 2>/dev/null || :; fi
    for m in proc dev; do
        if mountpoint -q "$work/root/$m"; then umount "$work/root/$m" || return; fi
    done
    rm -rf -- "$work"
}
trap cleanup EXIT
root=$work/root
last=''
for instance in 1 2; do
    mkdir "$root"
    tar --zstd -xf "$1" -C "$root"
    check_alpine_rootfs "$root" "$(uname -m)"
    test -L "$root/etc/runlevels/default/sshd"
    mkdir -p "$root/run/sshd" "$root/proc" "$root/dev"
    mount --bind /dev "$root/dev"
    mount -t proc proc "$root/proc"
    chroot "$root" /usr/bin/ssh-keygen -A
    fingerprint=$(ssh-keygen -lf "$root/etc/ssh/ssh_host_ed25519_key.pub" | awk '{print $2}')
    test -n "$fingerprint"
    test "$fingerprint" != "$last"
    last=$fingerprint
    echo "[127.0.0.1]:22222 $(cat "$root/etc/ssh/ssh_host_ed25519_key.pub")" > "$work/hosts"
    chroot "$root" /usr/sbin/sshd -t
    chroot "$root" /usr/sbin/sshd -T > "$work/effective"
    grep -Fxi 'permitrootlogin yes' "$work/effective"
    grep -Fxi 'passwordauthentication yes' "$work/effective"
    grep -Fxi 'pubkeyauthentication yes' "$work/effective"
    grep -Fxi 'permitemptypasswords no' "$work/effective"
    password=$(openssl rand -hex 24)
    printf 'root:%s\n' "$password" | chroot "$root" /bin/sh -c chpasswd
    for boot in 1 2; do
        chroot "$root" /usr/sbin/sshd -D -e -p 22222 &
        pid=$!
        sleep 1
        result=$(SSHPASS="$password" sshpass -e ssh -p 22222 -o ConnectTimeout=8 -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$work/hosts" -o HostKeyAlgorithms=ssh-ed25519 -o PreferredAuthentications=password -o PubkeyAuthentication=no root@127.0.0.1 'id -u')
        test "$result" = 0
        kill "$pid"
        wait "$pid" || { code=$?; [[ $code == 255 || $code == 143 ]]; }
        pid=
        echo "Disposable copy $instance / sshd start $boot: password authentication passed"
    done
    umount "$root/proc"
    umount "$root/dev"
    rm -rf -- "$root"
done
