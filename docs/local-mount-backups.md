# Local application-config backups to NFS

Two node-pinned Kubernetes CronJobs run nightly in Europe/Dublin:

| Job | Time | Sources |
| --- | --- | --- |
| backup-local-mounts-hm60 | 02:15 | Pinchflat, Jellyfin config, Radarr |
| backup-local-mounts-rkd-um560 | 02:45 | Deluge, Frigate config, Home Assistant config, Node-RED user data |

Database connections use SQLite `mode=ro`, so main database files are not changed.
Source directories are writable solely because WAL-mode databases may require
SQLite to create/rebuild shared-memory sidecar files, including historical databases
without an existing SHM file. The script otherwise only reads source files.
The container starts as root with restricted capabilities to read protected app
secrets (for example Home Assistant auth files). SQLite snapshots run as each
database file’s owner; archives are staged on local scratch and published to NFS
as UID/GID 1000 to respect root-squashed exports. Backup files are private (0600).
The backup container mounts
`192.168.1.95:/mnt/public/homelab/local-mount-backups` directly over NFS, so a
missing host NAS mount cannot redirect backups onto the node's local disk.
Files appear on the existing NAS share under
`/home/rkd/.nas/homelab/local-mount-backups/<node>/<app>/<UTC timestamp>.tar.gz`.
Large archive writes are flushed every 16MiB, and the backup container has a 1Gi
memory limit to provide headroom for filesystem cache as well as Python.
Each archive contains `_backup_manifest.json` and has a SHA256 sidecar.
Seven completed versions per app are retained; pruning happens only after a new
backup succeeds. Failed attempts retain `.partial` evidence and fail the Job.

SQLite files are identified by their header, backed up using SQLite's online
backup API into local scratch space, and checked with `PRAGMA quick_check` before
being put in the archive at their original relative path. Source database files,
WAL/SHM/journal files are never blindly copied. A database-looking file that
cannot be read as SQLite fails the backup; there is no raw-copy fallback.
Snapshots are consistent per database, not one transaction across an entire app.
Ordinary app files can change during the run, so they are not whole-filesystem
snapshots. Sources and applications are not stopped.

Logs, historical `.corrupt`/`.db.bak*`/`.db.bkup`/`.db.old` files, Windows thumbnail
caches and Python caches are excluded. The initial validation found a malformed
historical Jellyfin `library.db.bak2`; it was left untouched, not repaired or
substituted for the active database. Bulk media,
Frigate recordings, HA media, Syncthing's synced files and Jellyfin cache are not
included. Immich's live PostgreSQL directory is intentionally excluded: the
existing `backup-postgres-immich` job performs its logical database backup.
Existing app-database and B2 backup jobs are unchanged. NFS copies do not replace
off-site backups.

## Restore

1. Select the app archive and verify `sha256sum -c <timestamp>.tar.gz.sha256`.
2. Stop the app and preserve its current config in a separate recovery directory.
3. Extract the archive into an empty staging directory, never directly over a live
   database. Inspect `_backup_manifest.json` and run SQLite `quick_check` on the
   extracted database(s). Do not copy stale WAL/SHM files from the live directory.
4. Install the restored config on the app's pinned node with its expected ownership
   (normally UID/GID 1000), then restart and verify the app. Preserve rollback data
   until the restoration has been verified.

Manual backup: `kubectl create job --from=cronjob/backup-local-mounts-hm60 NAME`.
CronJob concurrencyPolicy prevents overlapping scheduled runs, but does not
prevent an operator from creating overlapping manual Jobs; avoid doing so.
