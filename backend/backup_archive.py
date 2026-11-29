"""Capacity and ZIP handling shared by live and offline full backups."""
import hashlib
import json
import logging
import re
import shutil
import stat
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path

from .common import DomainError, json_dumps, now

MAX_BACKUP_BYTES = 5 * 1024 ** 3
COPY_CHUNK_BYTES = 1024 ** 2
BACKUP_RETENTION_COUNT = 3
BACKUP_TIMESTAMP = r'\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}[+-]\d{2}-\d{2}'
DAILY_BACKUP_NAME = re.compile(r'auto-(\d{4}-\d{2}-\d{2})(?:-[0-9a-f]{8})?\.sqlite')
MANUAL_ARCHIVE_NAME = re.compile(rf'(?:manual|full)-{BACKUP_TIMESTAMP}(?:-[0-9a-f]{{8}})?\.zip')
DEPLOYMENT_RECEIPT_NAME = re.compile(rf'deployment-({BACKUP_TIMESTAMP}-[0-9a-f]{{8}})\.json')
MIGRATION_ARCHIVE_NAME = re.compile(rf'protected-upgrade-{BACKUP_TIMESTAMP}\.zip')
LOGGER = logging.getLogger(__name__)


def daily_backup_groups(directory):
    groups = defaultdict(list)
    for database in sorted(directory.glob('auto-*.sqlite')):
        match = DAILY_BACKUP_NAME.fullmatch(database.name)
        notes = database.with_suffix('.notes.zip')
        if match and all(p.is_file() and not p.is_symlink() for p in (database, notes)):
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


def deployment_backup_groups(directory, runtime_dir):
    groups = {}
    for receipt in sorted(runtime_dir.glob('deployment-*.json'), reverse=True):
        match = DEPLOYMENT_RECEIPT_NAME.fullmatch(receipt.name)
        if not match or receipt.is_symlink():
            continue
        evidence = json.loads(receipt.read_text())
        if evidence.get('status') != 'verified':
            continue

        label = match[1]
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


def remove_backup_group(paths):
    """Stage one recovery point together and roll back moves on failure."""
    staging = Path(tempfile.mkdtemp(prefix='.rotation-', dir=paths[0].parent))
    moved = []
    try:
        for path in paths:
            path.rename(staging / path.name)
            moved.append(path)
    except OSError:
        for path in reversed(moved):
            (staging / path.name).rename(path)
        staging.rmdir()
        raise
    shutil.rmtree(staging)


def prune_daily_backups(directory, created):
    try:
        groups = daily_backup_groups(directory)
        for paths in list(groups.values())[BACKUP_RETENTION_COUNT:]:
            if created not in paths:
                remove_backup_group(paths)
    except OSError:
        LOGGER.warning('日常自动备份轮转未完成，已保留新备份', exc_info=True)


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
