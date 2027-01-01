#!/usr/bin/env python3
"""Run a read-only storage check as the fnOS package account."""

import argparse
import json
import os
import pwd

from backend_config import BackendConfigError, load_backend
from storage import StorageStatus

PACKAGE_USER = "pvestorage_lab"


def _is_package_user():
    uid = os.geteuid()
    try:
        return uid != 0 and pwd.getpwuid(uid).pw_name == PACKAGE_USER
    except KeyError:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("simulation", "observation"), default="simulation",
                        help="require this mode (observation always requires a valid private profile)")
    args = parser.parse_args(argv)
    if not _is_package_user():
        print(json.dumps({"result": "package_user_required"}))
        return 2
    try:
        profile = load_backend(os.environ.get("TRIM_PKGETC"), expected_mode=args.mode)
    except BackendConfigError as exc:
        print(json.dumps({"result": str(exc)}))
        return 2
    snapshot = profile.backend.snapshot()
    ready = sum(not snapshot.get(target.storage_id, StorageStatus()).blockers(target)
                for target in profile.targets)
    outcome = "unavailable" if not snapshot else "ready" if ready == len(profile.targets) else "blocked"
    print(json.dumps({"mode": profile.mode, "result": outcome, "ready_targets": ready,
                      "total_targets": len(profile.targets)}, sort_keys=True))
    return 0 if outcome == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
