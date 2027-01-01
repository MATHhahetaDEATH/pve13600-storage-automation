#!/bin/bash
# The named Unraid event determines which root-only request to publish.
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
case "${0##*/}" in
    disks_mounted) operation=mounted ;;
    stopping|unmounting_disks) operation=unmounting ;;
    *) exit 2 ;;
esac
if ! /run/pvestorage-worker/storage-supervisor "$operation"; then
    logger -t pvestorage-worker "Unable to publish lifecycle request: $operation"
    exit 1
fi
