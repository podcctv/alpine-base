# shellcheck shell=bash
# Source this file in Bash. All checks use the reviewed lock, never the
# candidate image or a caller-provided value as the source of trust.
_runman_validator="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/validate-runman-feed.py"
_runman_lock=$(python3 "$_runman_validator" --policy) || return 1
read -r ALPINE_VERSION ALPINE_OPENSSH_FIXED_VERSION <<< "$_runman_lock"
ALPINE_BRANCH=$ALPINE_VERSION
unset _runman_lock

# Accept Linux or Runman architecture names. Local packaging can check both
# architectures on one machine without running anything from either rootfs.
check_openssh_db() {
    python3 "$_runman_validator" --db "$1" "$2"
}

check_alpine_packages() {
    python3 "$_runman_validator" --packages "$1" "$2"
}

check_alpine_rootfs() {
    python3 "$_runman_validator" --rootfs "$1" "$2"
}
