#!/bin/bash
# Uses a synthetic foreground program and never opens a socket.
set -eu
base=$(mktemp -d)
trap 'rm -rf "$base"' EXIT
launcher=$(cd "$(dirname "$0")" && pwd)/run-observation.sh
release=$base/release
private=$base/private
mkdir "$release" "$private"
cat > "$release/storage-worker" <<'PROGRAM'
#!/bin/bash
printf '%s\n' "$@"
PROGRAM
chmod 0700 "$release/storage-worker"

if [ "$(id -u)" -eq 0 ]; then
    if "$launcher" "$release" "$private" 12345 >/dev/null 2>&1; then exit 1; fi
    printf '%s\n' 'Root rejection passed; positive checks require an unprivileged user.'
    exit 0
fi
if "$launcher" "$release" "$private" 12345 >/dev/null 2>&1; then exit 1; fi
for name in authorization.json server.pem server.key client-ca.pem; do
    printf '%s\n' synthetic > "$private/$name"
done
cat > "$base/expected" <<EXPECTED
-mode
observation
-listen
localhost:9443
-snapshot-gid
12345
-tls-config
$private/authorization.json
-tls-cert
$private/server.pem
-tls-key
$private/server.key
-client-ca
$private/client-ca.pem
EXPECTED
"$launcher" "$release" "$private" 12345 > "$base/actual"
diff "$base/expected" "$base/actual"
if "$launcher" "$release" "$private" 12345 "" >/dev/null 2>&1; then exit 1; fi
mv "$private/server.key" "$private/stub"
ln -s stub "$private/server.key"
if "$launcher" "$release" "$private" 12345 >/dev/null 2>&1; then exit 1; fi
printf '%s\n' 'Synthetic launcher checks passed.'
