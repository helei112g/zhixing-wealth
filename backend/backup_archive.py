"""Capacity and ZIP handling shared by live and offline full backups."""
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import struct
import tempfile
import zipfile
import zlib
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from .common import DomainError, json_dumps, now
from .notes import references

MAX_BACKUP_BYTES = 5 * 1024 ** 3
COPY_CHUNK_BYTES = 1024 ** 2
BACKUP_RETENTION_COUNT = 3
BACKUP_TIMESTAMP = r'\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}[+-]\d{2}-\d{2}'
DAILY_BACKUP_NAME = re.compile(r'auto-(\d{4}-\d{2}-\d{2})(?:-[0-9a-f]{8})?\.sqlite')
MANUAL_ARCHIVE_NAME = re.compile(rf'(?:manual|full)-{BACKUP_TIMESTAMP}(?:-[0-9a-f]{{8}})?\.zip')
DEPLOYMENT_RECEIPT_NAME = re.compile(rf'deployment-({BACKUP_TIMESTAMP}-[0-9a-f]{{8}})\.json')
MIGRATION_ARCHIVE_NAME = re.compile(rf'protected-upgrade-{BACKUP_TIMESTAMP}\.zip')
LOGGER = logging.getLogger(__name__)


def regular_file_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISREG(info.st_mode):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=64)
def _valid_daily_backup(database, notes, database_identity, notes_identity):
    try:
        db = sqlite3.connect(database.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)
        try:
            db.row_factory = sqlite3.Row
            if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                return False
            paths = references(db)
        finally:
            db.close()
        with zipfile.ZipFile(notes) as archive:
            entries = archive.infolist()
            if any(entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for entry in entries):
                return False
            names = [entry.filename for entry in entries]
            return len(names) == len(paths) and set(names) == paths and archive.testzip() is None
    except (OSError, sqlite3.DatabaseError, DomainError, zipfile.BadZipFile, RuntimeError,
            EOFError, ValueError, struct.error, zlib.error):
        return False


def valid_daily_backup(database):
    notes = database.with_suffix('.notes.zip')
    database_identity = regular_file_identity(database)
    notes_identity = regular_file_identity(notes)
    return bool(database_identity and notes_identity and
                _valid_daily_backup(database, notes, database_identity, notes_identity))


def daily_backup_groups(directory):
    groups = defaultdict(list)
    for database in sorted(directory.glob('auto-*.sqlite')):
        match = DAILY_BACKUP_NAME.fullmatch(database.name)
        notes = database.with_suffix('.notes.zip')
        if match and valid_daily_backup(database):
            groups[match[1]].extend((database, notes))
    return dict(sorted(groups.items(), reverse=True))


def manual_archives(directory):
    files = []
    for path in directory.glob('*.zip'):
        if not MANUAL_ARCHIVE_NAME.fullmatch(path.name):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            files.append((info.st_mtime_ns, path))
    return [path for _, path in sorted(files, reverse=True)]


def verified_deployments(runtime_dir):
    for receipt in sorted(runtime_dir.glob('deployment-*.json'), reverse=True):
        match = DEPLOYMENT_RECEIPT_NAME.fullmatch(receipt.name)
        if not match or receipt.is_symlink():
            continue
        evidence = json.loads(receipt.read_text())
        if evidence.get('status') == 'verified':
            yield match[1], evidence


def deployment_backup_groups(directory, runtime_dir):
    groups = {}
    for label, evidence in verified_deployments(runtime_dir):
        expected = {'after_backup': f'protected-after-deployment-{label}.zip'}
        if 'before_backup' in evidence or evidence.get('before_fingerprint') is not None:
            expected['before_backup'] = f'protected-before-deployment-{label}.zip'
        if migration := evidence.get('migration_backup'):
            name = Path(migration['backup']).name
            if not MIGRATION_ARCHIVE_NAME.fullmatch(name):
                continue
            expected['migration_backup'] = name

        paths = [directory / name for name in expected.values()]
        recorded = all(Path(evidence.get(key, {}).get('backup', '')).name == name
                       for key, name in expected.items())
        if recorded and all(p.is_file() and not p.is_symlink() for p in paths):
            groups[label] = paths
    return groups


def recover_daily_writes(directory):
    for pending in directory.glob('auto-*.notes.zip.pending'):
        database = pending.with_name(pending.name.removesuffix('.notes.zip.pending') + '.sqlite')
        notes = database.with_suffix('.notes.zip')
        if (DAILY_BACKUP_NAME.fullmatch(database.name) and regular_file_identity(pending)
                and not notes.exists() and not notes.is_symlink()):
            if regular_file_identity(database):
                database.unlink()
            pending.unlink()


def _restore_rotation(staging):
    for saved in staging.iterdir():
        target = staging.parent / saved.name
        if not regular_file_identity(saved) or target.exists() or target.is_symlink():
            raise OSError('备份轮转暂存文件冲突，已保留恢复材料')
        saved.rename(target)
    staging.rmdir()


def recover_backup_rotations(directory, *, kind):
    for staging in directory.glob(f'.rotation-{kind}-*'):
        if staging.is_dir() and not staging.is_symlink():
            _restore_rotation(staging)
    for trash in directory.glob(f'.rotation-trash-{kind}-*'):
        if trash.is_dir() and not trash.is_symlink():
            shutil.rmtree(trash)


def remove_backup_group(paths, *, kind):
    """Commit the whole rotation through a directory rename before deleting its files."""
    staging = Path(tempfile.mkdtemp(prefix=f'.rotation-{kind}-', dir=paths[0].parent))
    trash = staging.with_name(staging.name.replace('.rotation-', '.rotation-trash-', 1))
    try:
        for path in paths:
            path.rename(staging / path.name)
        staging.rename(trash)
    except OSError:
        _restore_rotation(staging)
        raise
    shutil.rmtree(trash)


def prune_daily_backups(directory, created):
    try:
        recover_backup_rotations(directory, kind='daily')
        groups = daily_backup_groups(directory)
        for paths in list(groups.values())[BACKUP_RETENTION_COUNT:]:
            if created not in paths:
                remove_backup_group(paths, kind='daily')
    except OSError:
        LOGGER.warning('日常自动备份轮转未完成，已保留新备份', exc_info=True)
        return False
    return True


def prune_manual_archives(directory, *, in_use=()):
    try:
        for path in manual_archives(directory)[BACKUP_RETENTION_COUNT:]:
            if path not in in_use:
                path.unlink()
    except OSError:
        LOGGER.warning('手工备份轮转未完成，已保留新备份', exc_info=True)


def check_size(size, label):
    if size > MAX_BACKUP_BYTES:
        raise DomainError(f'{label}超过5 GiB')


def check_database_capacity(db):
    pages = db.execute('PRAGMA page_count').fetchone()[0]
    page_size = db.execute('PRAGMA page_size').fetchone()[0]
    check_size(pages * page_size, '数据库')


def file_sha256(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def write_archive(target, database, notes, *, schema, application):
    manifest = {
        'format': 2, 'schema': schema, 'created_at': now(), 'application': application,
        'sha256': file_sha256(database), 'note_files': {},
    }
    with zipfile.ZipFile(target, 'x', zipfile.ZIP_DEFLATED) as archive:
        # Writing a file path lets zipfile stream it and use ZIP64 when needed.
        archive.write(database, 'portfolio.sqlite')
        for name, content in notes:
            manifest['note_files'][name] = hashlib.sha256(content).hexdigest()
            archive.writestr(name, content)
        archive.writestr('manifest.json', json_dumps(manifest))
    with zipfile.ZipFile(target) as archive:
        if archive.testzip() is not None:
            raise DomainError('完整备份压缩校验失败')


def extract_database(archive, database, info):
    with archive.open(info) as source, database.open('xb') as target:
        shutil.copyfileobj(source, target, COPY_CHUNK_BYTES)
    return file_sha256(database)
