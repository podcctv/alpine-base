#!/usr/bin/env bash
set -euo pipefail
here=$(cd -- "$(dirname -- "$0")" && pwd)
if [[ ${ALPINE_BASE_RELEASE_TAG:-continuous} != continuous ]]; then
    echo "Only the verified podcctv/alpine-base continuous release is supported" >&2
    exit 2
fi
if (( $# == 0 )); then
    set -- --www "$here/../incus-server/www"
fi
exec python3 -I "$here/sync_runman.py" "$@"
