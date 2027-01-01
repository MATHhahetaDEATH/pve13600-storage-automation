#!/bin/bash
# Run as root before emhttpd starts. All inputs are operator-provisioned.
set -eu
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
source_dir=/boot/config/pvestorage-worker
runtime=/run/pvestorage-worker
plugin=/usr/local/emhttp/plugins/pvestorage-worker

[ "$(id -u)" = 0 ]
[ "$#" = 3 ]
for digest in "$@"; do
    [[ $digest =~ ^[0-9a-f]{64}$ ]]
done
[ -f "$source_dir/enabled" ] && [ ! -L "$source_dir/enabled" ] || exit 0

# Verify copied bytes before executing them. Keep boot files and log output
# out of the service's working directory and standard descriptors.
[[ $(stat -c '%u:%a:%F' /run) =~ ^0:[0-7][0145][0145]:directory$ ]]
[ "$(stat -f -c '%T' /run)" = tmpfs ]
read -r block_size available_blocks < <(stat -f -c '%S %a' /run)
(( block_size * available_blocks >= 20 * 1024 * 1024 ))
stage=$(mktemp -d /run/pvestorage-bootstrap.XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
for name in storage-supervisor settings.json worker-event.sh; do
    [ -f "$source_dir/$name" ] && [ ! -L "$source_dir/$name" ]
    case "$name" in
        storage-supervisor) limit=16777216 ;;
        *) limit=16384 ;;
    esac
    head -c "$((limit + 1))" -- "$source_dir/$name" > "$stage/$name"
    [ "$(stat -c '%s' "$stage/$name")" -le "$limit" ]
done
(
    cd "$stage"
    printf '%s  %s\n' "$1" storage-supervisor "$2" settings.json "$3" worker-event.sh | sha256sum -c --status
)
chmod 0700 "$stage/storage-supervisor"
"$stage/storage-supervisor" init
(
    flock -n 9
    # Preserve existing bootstrap bytes on repeated invocation. Replacing
    # the supervisor or its settings is an offline, next-boot operation.
    for name in storage-supervisor settings.json; do
        if [ -e "$runtime/$name" ]; then
            [ ! -L "$runtime/$name" ] && cmp -s "$stage/$name" "$runtime/$name"
        fi
    done
    for name in storage-supervisor settings.json; do
        if [ ! -e "$runtime/$name" ]; then
            mv -T -- "$stage/$name" "$runtime/$name"
        fi
    done
    mkdir -p -- "$plugin/event"
    for event in disks_mounted stopping unmounting_disks; do
        install -m 0700 -- "$stage/worker-event.sh" "$plugin/event/$event"
    done
    (
        cd "$runtime"
        exec setsid "$runtime/storage-supervisor" serve 9>&- </dev/null >/dev/null 2>&1
    ) &
) 9>"$runtime/bootstrap.lock"
