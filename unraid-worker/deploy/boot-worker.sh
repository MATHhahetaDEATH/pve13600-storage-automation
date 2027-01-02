#!/bin/bash
# Run as root before emhttpd starts. All inputs are operator-provisioned.
set -eu
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C
source_dir=/boot/config/pvestorage-worker
runtime=/run/pvestorage-worker
guard=/run/.pvestorage-worker-bootstrap
plugin=/usr/local/emhttp/plugins/pvestorage-worker

[ "$(id -u)" = 0 ]
[ "$#" = 3 ]
for digest in "$@"; do
    [[ $digest =~ ^[0-9a-f]{64}$ ]]
done
[ -f "$source_dir/enabled" ] && [ ! -L "$source_dir/enabled" ] || exit 0

fail() {
    printf 'pvestorage-worker: %s\n' "$1" >&2
    exit 1
}

# Lock on the parent tmpfs before inspecting or creating the mountpoint.
[[ $(stat -c '%u:%a:%F' /run) =~ ^0:[0-7][0145][0145]:directory$ ]]
[ "$(stat -f -c '%T' /run)" = tmpfs ]
mkdir -m 0700 -- "$guard" 2>/dev/null || [ -d "$guard" ]
[ "$(stat -c '%u:%g:%a:%F' "$guard")" = '0:0:700:directory' ]
exec 9<"$guard"
flock -w 10 9 || fail 'bootstrap lock unavailable'

mount_record() {
    awk -v path="$runtime" '
        $5 == path { count++; id = $1; root = $4; options = $6
            for (i = 7; i <= NF && $i != "-"; i++);
            type = $(i+1); source = $(i+2)
        }
        index($5, path "/") == 1 { nested = 1 }
        END {
            if (nested || count > 1) exit 1
            if (!count) exit 0
            options = "," options ","
            if (root != "/" || type != "tmpfs" || source != "pvestorage-worker" ||
                options !~ /,rw,/ || options !~ /,nosuid,/ || options !~ /,nodev,/ ||
                options ~ /,noexec,/) exit 1
            print id
        }
    ' /proc/self/mountinfo
}

stage=
created=0
complete=0
installed_events=()
receipt=$guard/mount-id
cleanup() {
    if [ -n "$stage" ]; then
        rm -rf -- "$stage"
    fi
    if [ "$complete" = 0 ]; then
        for event_file in "${installed_events[@]}"; do
            rm -f -- "$event_file"
        done
        if [ "$created" = 1 ]; then
            if umount -- "$runtime"; then
                rm -f -- "$receipt"
            else
                printf '%s\n' 'pvestorage-worker: bootstrap failed and private mount remains busy' >&2
            fi
        fi
    fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

[ ! -L "$runtime" ] || fail 'runtime path is a symbolic link'
mount_id=$(mount_record) || fail 'unknown or stacked runtime mount'
if [ -z "$mount_id" ]; then
    [ ! -e "$receipt" ] && [ ! -L "$receipt" ] || fail 'stale runtime mount receipt'
    if [ ! -e "$runtime" ]; then
        mkdir -m 0711 -- "$runtime"
    fi
    [ "$(stat -c '%u:%g:%a:%F' "$runtime")" = '0:0:711:directory' ] || fail 'unsafe runtime mountpoint'
    contents=$(ls -A -- "$runtime") || fail 'cannot inspect runtime mountpoint'
    [ -z "$contents" ] || fail 'runtime mountpoint is not empty'
    mount -t tmpfs -o size=64m,exec,nosuid,nodev,uid=0,gid=0,mode=0711 pvestorage-worker "$runtime"
    created=1
    mount_id=$(mount_record) || fail 'cannot verify new runtime mount'
    [ -n "$mount_id" ] || fail 'runtime mount missing after mount'
    printf '%s\n' "$mount_id" > "$receipt"
else
    [ -f "$receipt" ] && [ ! -L "$receipt" ] &&
        [ "$(stat -c '%u:%g:%a:%h:%F' "$receipt")" = '0:0:600:1:regular file' ] &&
        [ "$(cat "$receipt")" = "$mount_id" ] || fail 'unrecognized runtime mount'
fi
[ "$(stat -c '%u:%g:%a:%F' "$runtime")" = '0:0:711:directory' ] || fail 'unsafe mounted runtime permissions'
[ "$(stat -f -c '%T' "$runtime")" = tmpfs ] || fail 'runtime filesystem is not tmpfs'
space=$(stat -f -c '%S %b %a' "$runtime") || fail 'cannot inspect runtime capacity'
read -r block_size blocks available_blocks <<< "$space"
(( block_size * blocks == 64 * 1024 * 1024 )) || fail 'incorrect runtime mount size'
(( block_size * available_blocks >= 20 * 1024 * 1024 )) || fail 'insufficient runtime space for bootstrap'

stage=$(mktemp -d "$runtime/.bootstrap.XXXXXXXX")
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
"$stage/storage-supervisor" init 9<&-

for name in storage-supervisor settings.json; do
    if [ -e "$runtime/$name" ] || [ -L "$runtime/$name" ]; then
        case "$name" in
            storage-supervisor) mode=700 ;;
            settings.json) mode=600 ;;
        esac
        [ "$(stat -c '%u:%g:%a:%h:%F' "$runtime/$name")" = "0:0:$mode:1:regular file" ] &&
            cmp -s "$stage/$name" "$runtime/$name" || fail 'bootstrap files differ from the running installation'
    fi
done
for name in storage-supervisor settings.json; do
    if [ ! -e "$runtime/$name" ]; then
        mv -T -- "$stage/$name" "$runtime/$name"
    fi
done
mkdir -p -- "$plugin/event"
for event in disks_mounted stopping unmounting_disks; do
    event_file=$plugin/event/$event
    if [ -e "$event_file" ] || [ -L "$event_file" ]; then
        [ "$(stat -c '%u:%g:%a:%h:%F' "$event_file")" = '0:0:700:1:regular file' ] &&
            cmp -s "$stage/worker-event.sh" "$event_file" || fail 'existing event hook differs'
    else
        installed_events+=("$event_file")
        install -m 0700 -- "$stage/worker-event.sh" "$event_file"
    fi
done
complete=1
if [ ! -L "$runtime/supervisor.lock" ] && flock -n "$runtime/supervisor.lock" true; then
    (
        cd "$runtime"
        exec setsid "$runtime/storage-supervisor" serve 9<&- </dev/null >/dev/null 2>&1
    ) &
fi
