#!/bin/bash
# Foreground launcher for review. Does not install, persist, or spawn a supervisor.
set -eu
umask 077

if [ "$#" -lt 3 ] || [ "$#" -gt 4 ]; then
    printf '%s\n' 'Usage: run-observation.sh ABS_RELEASE_DIR ABS_TLS_DIR SNAPSHOT_GID [LISTEN]' >&2
    exit 2
fi
if [ "$(id -u)" -eq 0 ]; then
    printf '%s\n' 'Run the Worker as the dedicated unprivileged account.' >&2
    exit 2
fi
release_dir=$1
private_dir=$2
snapshot_gid=$3
listen=${4-localhost:9443}
case "$snapshot_gid" in
    ''|0|0*|*[!0-9]*) printf '%s\n' 'A positive numeric snapshot GID is required.' >&2; exit 2 ;;
esac
for directory in "$release_dir" "$private_dir"; do
    case "$directory" in
        /*) ;;
        *) printf '%s\n' 'Use absolute release and private directory paths.' >&2; exit 2 ;;
    esac
    if [ ! -d "$directory" ] || [ -L "$directory" ]; then
        printf '%s\n' 'Release or private directory is unavailable.' >&2
        exit 2
    fi
done

binary=$release_dir/storage-worker
if [ ! -f "$binary" ] || [ -L "$binary" ] || [ ! -x "$binary" ]; then
    printf '%s\n' 'Worker binary is unavailable.' >&2
    exit 2
fi
for name in authorization.json server.pem server.key client-ca.pem; do
    file=$private_dir/$name
    if [ ! -f "$file" ] || [ -L "$file" ] || [ ! -r "$file" ]; then
        printf '%s\n' 'Private Worker configuration or TLS material is unavailable.' >&2
        exit 2
    fi
done
if [ -z "$listen" ]; then
    printf '%s\n' 'Listen address is empty.' >&2
    exit 2
fi

exec "$binary" -mode observation -listen "$listen" \
    -snapshot-gid "$snapshot_gid" -tls-config "$private_dir/authorization.json" -tls-cert "$private_dir/server.pem" \
    -tls-key "$private_dir/server.key" -client-ca "$private_dir/client-ca.pem"
