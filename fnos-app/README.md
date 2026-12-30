# PVE Storage Lab · fnOS storage simulation

The fnOS native service serves simulated storage status, migration previews
and a JSON health endpoint via the unified gateway and a Unix domain socket. Uses only
the Python 3.11 standard library and vanilla HTML/CSS/JS.

## Layout

```text
fnos-app/
├── manifest                 # package metadata (key=value, not JSON)
├── config/
│   ├── privilege            # run-as=package
│   └── resource             # no resources / no API scopes
├── app/
│   ├── ui/
│   │   ├── config           # gateway entry (.url)
│   │   └── images/          # icon_64.png, icon_256.png
│   ├── server/main.py       # stdlib HTTP server over Unix socket
│   └── www/                 # index.html, style.css, app.js
├── cmd/main                 # start/stop/status lifecycle script
├── wizard/                  # empty wizard steps (install/upgrade/uninstall/config)
├── ICON.PNG / ICON_256.PNG
└── tests/test_app.py        # local automated tests (stdlib unittest)
```

## Local test (macOS, no fnOS / fnpack / sudo)

```bash
python3 -m unittest discover -s fnos-app/tests -v
python3 .agents/skills/fnos-developer-skill/scripts/validate_fnos_project.py fnos-app
```

The tests use temporary directories and local Unix sockets. On Linux the
lifecycle suite uses the real `cmd/main` and pidfds. On macOS it exercises the
same Python controller and Socket operations with simulated Linux process
identity and signal interfaces.

The deployed lifecycle requires Linux pidfds, readable `/proc` process and
boot identity, and a package-managed target directory on a filesystem that
supports hard links to Unix Socket nodes. The controller fails closed if it
cannot verify a recorded process. Stop the previous version before upgrading
so it can remove its legacy PID-only record and Socket.

## Build the .fpk (on a machine with fnpack 1.3.x)

```bash
fnpack build --directory fnos-app --nosign   # local debug only, not for publishing
fnpack build --directory fnos-app            # signed package (requires a developer cert)
```

## Install / test on a fnOS device

```bash
appcenter-cli install-fpk pvestorage-lab-1.1.0.fpk
appcenter-cli list
appcenter-cli start pvestorage-lab
```

## Unverified / target-machine checks

- `maintainer_url` is a placeholder (`https://example.com`); replace before publish.
- `os_min_version=1.2.0` follows the official manifest example; the unified
  gateway's minimum fnOS version is not stated explicitly in the docs and must
  be confirmed on the target / latest documentation.
- The Python 3 interpreter is resolved as `python3.11` then `python3`; whether
  fnOS requires declaring a runtime via `install_dep_apps` must be confirmed.
- The gateway's exact socket access user and the `chmod 0666` socket mode
  (matching the official lifecycle template) must be verified on the target.
- The gateway forwards the full `/app/{appname}/...` path to the socket; this
  app handles both the full prefixed path and the bare path, so it works either
  way, but the actual behavior should be confirmed once on the target.
