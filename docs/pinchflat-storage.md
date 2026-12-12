# Pinchflat storage

Pinchflat runs on `hm60`; its SQLite-bearing `/config` is local ext4 at
`/home/rkd/.local/share/pinchflat/config`. Downloads remain on the NAS at
`/home/rkd/.nas/YouTube`.

The 2026-12-12 migration copied the config while the workload was stopped,
verified the database copy checksum, and ran SQLite `quick_check` on the local copy.
The original NAS config at `/home/rkd/.nas/homelab/pinchflat/config` was retained,
as was a local pre-cutover backup at
`/home/rkd/.local/share/pinchflat/migration-backup-20261212`.

The image is pinned to the pre-migration digest to isolate this storage change.
`JOURNAL_MODE=delete` is unchanged. Deployment strategy is Recreate: never run two
instances against this config directory. The config hostPath requires an existing
directory so a misplaced deployment cannot silently initialize an empty database.
The init container only adjusts local config permissions, not the NAS downloads.

For rollback, stop the workload before changing any database path. The retained
NAS copy is a cutover snapshot and will not include writes made locally afterward.
Take a fresh consistent backup before any subsequent migration. Include the local
config in the homelab backup plan; do not treat the old NAS copy as a current backup.

Daily ongoing backup is now provided by `backup-local-mounts-hm60` at 02:15
Europe/Dublin. See [local-mount-backups.md](local-mount-backups.md) for retention,
coverage and restore steps.
