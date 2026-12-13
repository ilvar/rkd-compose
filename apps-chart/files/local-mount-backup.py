"""Versioned app-config archives with online SQLite snapshots; no raw DB fallback."""
from contextlib import contextmanager
import shutil
import datetime as dt
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tarfile
import tempfile
import time

class SyncWriter:
    """Bound dirty page-cache charges while staging/uploading large archives."""
    def __init__(self, raw):
        self.raw, self.pending = raw, 0
    def __getattr__(self, name):
        return getattr(self.raw, name)
    def write(self, data):
        written = self.raw.write(data)
        self.pending += written
        if self.pending >= 16 * 1024 * 1024:
            self.raw.flush()
            os.fsync(self.raw.fileno())
            self.pending = 0
        return written

os.umask(0o077)
config = json.loads(Path('/settings/sources.json').read_text())
root = Path('/nfs') / config['destination'].lstrip('/') / config['node']
@contextmanager
def as_user(uid, gid):
    previous_uid, previous_gid = os.geteuid(), os.getegid()
    try:
        os.setegid(gid)
        os.seteuid(uid)
        yield
    finally:
        os.seteuid(previous_uid)
        os.setegid(previous_gid)

with as_user(1000, 1000):
    root.mkdir(parents=True, exist_ok=True)
stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
failures = []

def excluded(rel, patterns):
    return any(fnmatch.fnmatch(rel.as_posix(), p) or any(fnmatch.fnmatch(part, p) for part in rel.parts) for p in patterns)

def sqlite_snapshot(src, dest):
    deadline = time.monotonic() + 300
    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError('SQLite snapshot exceeded 300s')
    with sqlite3.connect(src.resolve().as_uri() + '?mode=ro', uri=True, timeout=30) as source:
        with sqlite3.connect(dest) as target:
            source.backup(target, pages=512, progress=progress, sleep=0.1)
            result = target.execute('PRAGMA quick_check').fetchall()
            if result != [('ok',)]:
                raise RuntimeError('SQLite quick_check failed: ' + repr(result[:5]))

for item in config['sources']:
    app = item['name']
    src = Path('/sources') / app
    out = root / app
    with as_user(1000, 1000):
        out.mkdir(exist_ok=True)
    archive = out / (stamp + '.tar.gz')
    partial = Path('/work') / (app + '-' + stamp + '.tar.gz.partial')
    report = {'app': app, 'node': config['node'], 'source': item['path'], 'created_at': stamp,
              'sqlite': [], 'excluded': item.get('exclude', []), 'files': 0}
    try:
        if not src.is_dir():
            raise FileNotFoundError('Required source is missing: ' + str(src))
        with tempfile.TemporaryDirectory(dir='/work', prefix=app+'-') as scratch:
            scratch = Path(scratch)
            paths = []
            for parent, dirs, files in os.walk(src, followlinks=False, onerror=lambda e: (_ for _ in ()).throw(e)):
                base = Path(parent)
                dirs[:] = sorted(d for d in dirs if not excluded((base/d).relative_to(src), item.get('exclude', [])))
                # Preserve directory symlinks, never traverse them outside the source.
                paths.extend(base/d for d in dirs)
                paths.extend(base/f for f in sorted(files))
            with partial.open('wb') as raw, tarfile.open(fileobj=SyncWriter(raw), mode='w:gz', compresslevel=3, dereference=False) as tar:
                for p in paths:
                    rel = p.relative_to(src)
                    if excluded(rel, item.get('exclude', [])) or p.name.endswith(('-wal', '-shm', '-journal')):
                        continue
                    try:
                        mode = p.lstat().st_mode
                    except FileNotFoundError:
                        continue  # Transient file removed by the running app.
                    if stat.S_ISLNK(mode) or stat.S_ISDIR(mode):
                        tar.add(p, arcname=rel.as_posix(), recursive=False)
                        continue
                    if not stat.S_ISREG(mode):
                        continue  # Sockets/FIFOs/locks are not restorable app state.
                    with p.open('rb') as f:
                        header = f.read(16)
                        is_sqlite = header == b'SQLite format 3\x00' or (not header and p.suffix.lower() in ('.db', '.sqlite', '.sqlite3'))
                    if not is_sqlite and p.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
                        raise RuntimeError("Not a readable SQLite database: " + str(rel))
                    if is_sqlite:
                        dest = scratch / f'database-{len(report["sqlite"])}.db'
                        try:
                            owner = p.stat()
                            os.chown(scratch, owner.st_uid, owner.st_gid)
                            # Create WAL/SHM bookkeeping as the DB owner, not root.
                            with as_user(owner.st_uid, owner.st_gid):
                                sqlite_snapshot(p, dest)
                        except Exception as exc:
                            raise RuntimeError(f"SQLite snapshot {rel}: {exc}") from exc
                        info = tar.gettarinfo(p, arcname=rel.as_posix())
                        info.size = dest.stat().st_size
                        with dest.open('rb') as f:
                            tar.addfile(info, f)
                        report['sqlite'].append(rel.as_posix())
                        dest.unlink()
                    else:
                        tar.add(p, arcname=rel.as_posix(), recursive=False)
                    report['files'] += 1
                manifest = scratch / 'manifest.json'
                manifest.write_text(json.dumps(report, indent=2)+'\n')
                tar.add(manifest, arcname='_backup_manifest.json')
        with partial.open('rb') as f:
            digest = hashlib.file_digest(f, 'sha256').hexdigest()
            os.fsync(f.fileno())
        size = partial.stat().st_size
        print(json.dumps({"status":"staged", "app":app, "bytes":size}), flush=True)
        os.chown(partial, 1000, 1000)
        with as_user(1000, 1000):
            nfs_partial = archive.with_suffix(archive.suffix + '.partial')
            with partial.open('rb') as source, nfs_partial.open('wb') as target:
                shutil.copyfileobj(source, SyncWriter(target), length=1024*1024)
                target.flush()
                os.fsync(target.fileno())
            os.replace(nfs_partial, archive)
            archive.with_suffix(archive.suffix+'.sha256').write_text(digest+'  '+archive.name+'\n')
            # Only prune our own timestamped, completed archives after this app succeeds.
            versions = sorted(p for p in out.iterdir() if re.fullmatch(r'\d{8}T\d{6}Z\.tar\.gz',p.name))
            for old in versions[:-int(config['keepVersions'])]:
                old.unlink()
                old.with_suffix(old.suffix+'.sha256').unlink(missing_ok=True)
        partial.unlink()
        print(json.dumps({'status':'complete', 'archive':str(archive), 'bytes':size,
                          'sqlite':report['sqlite'], 'files':report['files'], 'sha256':digest}), flush=True)
    except Exception as exc:
        failures.append(app)
        print(json.dumps({'status':'FAILED','app':app,'error':str(exc)}), flush=True)
        # Leave .partial evidence; never publish failed archives or prune good ones.
if failures:
    sys.exit('Failed app backups: '+', '.join(failures))
