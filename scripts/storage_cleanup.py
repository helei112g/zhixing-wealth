"""Explicit, hash-checked cleanup of rebuildable files; never prune ledger history."""
import hashlib
import json
import os
import re
import shutil
import stat
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from backend import backup_archive
from backend.common import DomainError, now
from backend.environment import LedgerProcessLock, config_path, read_config


RELEASE_RETENTION_COUNT = 4
VERIFICATION_RETENTION_COUNT = 5
RETIRED_RELEASE = re.compile(r'\.rotation-trash-release-[0-9a-f]{32}')
RETIRED_VERIFICATION = re.compile(r'\.rotation-trash-verification-[0-9a-f]{32}')
ROUND_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,79}')
VERIFICATION_FILES = {'.png', '.jpg', '.jpeg', '.webp', '.html', '.json', '.log', '.txt'}


def file_hash(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def inventory(path):
    """Hash names, contents and symlink targets without following symlinks."""
    path = Path(path)
    entries = [path]
    if path.is_dir() and not path.is_symlink():
        for base, dirs, files in os.walk(path, followlinks=False):
            entries.extend(Path(base) / name for name in dirs + files)
    result = hashlib.sha256()
    size = 0
    for entry in sorted(set(entries)):
        mode = entry.lstat().st_mode
        relative = '.' if entry == path else entry.relative_to(path).as_posix()
        if stat.S_ISLNK(mode):
            record = ['link', relative, os.readlink(entry)]
        elif stat.S_ISDIR(mode):
            record = ['dir', relative]
        elif stat.S_ISREG(mode):
            size += entry.stat().st_size
            record = ['file', relative, file_hash(entry)]
        else:
            raise DomainError('清理候选含特殊文件，拒绝处理')
        result.update(json.dumps(record, ensure_ascii=False).encode())
    return {'sha256': result.hexdigest(), 'bytes': size}


def safe_path(root, relative):
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute() or any(p in ('.', '..') for p in parts):
        raise DomainError('清理路径必须位于工作区')
    path = root
    for part in parts:
        path /= part
        if path.is_symlink():
            raise DomainError('清理目标或父目录不能是符号链接')
    if not path.is_relative_to(root):
        raise DomainError('清理路径超出工作区')
    return path


def cleanup_locations(root, environment):
    config = config_path(root, environment)
    if config.is_file():
        values = read_config(config)
        return values['runtime_dir'], values['data_dir'] / 'backups'
    base = config.parent
    return base / '.runtime', base / 'data/backups'


def retained_releases(root, runtime_dir, backups):
    installs = safe_path(root, 'runtime/releases')
    current = root / 'runtime/current'
    pending = root / 'runtime/current.pending'
    guard = runtime_dir / 'deployment-guard.json'
    if pending.exists() or pending.is_symlink() or guard.exists() or guard.is_symlink():
        raise DomainError('部署尚未结束，暂不能清理程序包')

    keep = set()
    if current.is_symlink():
        if current.resolve().parent != installs:
            raise DomainError('当前版本指针超出发布目录')
        keep.add(current.resolve().name)
    deploy = root / 'runtime/last-deployment.json'
    if deploy.is_file():
        previous = json.loads(deploy.read_text()).get('previous')
        if previous: keep.add(previous)
    dev_runtime, _ = cleanup_locations(root, 'dev')
    for record in (runtime_dir / 'server.json', dev_runtime / 'server.json'):
        if record.is_file():
            running = Path(json.loads(record.read_text()).get('root', '')).resolve()
            if running.parent == installs: keep.add(running.name)
    command_root = Path(__file__).resolve().parents[1]
    if command_root.parent == installs:
        keep.add(command_root.name)

    valid = {}
    failed = set()
    for path in installs.iterdir() if installs.is_dir() else []:
        if path.is_symlink() or not path.is_dir(): continue
        manifest = path / 'release.json'
        if manifest.is_file() and not manifest.is_symlink():
            info = json.loads(manifest.read_text())
            if info.get('release') != path.name or not info.get('checks', {}).get('browser'):
                continue
            valid[path.name] = info.get('built_at', '')
        elif (path / 'prepare-failed.json').is_file():
            failed.add(path.name)

    groups = backup_archive.deployment_backup_groups(backups, runtime_dir)
    protected_labels = set(list(groups)[:backup_archive.BACKUP_RETENTION_COUNT])
    deployed = {}
    for label, evidence in backup_archive.verified_deployments(runtime_dir):
        for name in (evidence.get('release'), evidence.get('previous')):
            if not isinstance(name, str) or not name or Path(name).name != name or name in ('.', '..'):
                continue
            deployed.setdefault(name, None)
            if label in protected_labels:
                keep.add(name)

    built = sorted(valid, key=lambda name: (valid[name], name), reverse=True)
    for name in [*deployed, *built]:
        if len(keep & valid.keys()) >= RELEASE_RETENTION_COUNT:
            break
        if name in valid:
            keep.add(name)
    return keep, set(valid) | failed, set(deployed)


def retired_paths(directory, pattern):
    return sorted(path for path in directory.iterdir()
                  if pattern.fullmatch(path.name) and not path.is_symlink() and path.is_dir()) if directory.is_dir() else []


def remove_tree(path, directory, kind):
    retired = directory / f'.rotation-trash-{kind}-{uuid.uuid4().hex}'
    path.rename(retired)
    shutil.rmtree(retired)


def rotate_deployed_releases(root, runtime_dir, backups):
    """Called after deployment acceptance, with the production runtime locked."""
    root = Path(root).resolve()
    keep, known, deployed = retained_releases(root, runtime_dir, backups)
    for path in retired_paths(root / 'runtime/releases', RETIRED_RELEASE):
        shutil.rmtree(path)
    deleted = []
    for name in sorted((known & deployed) - keep):
        path = safe_path(root, f'runtime/releases/{name}')
        remove_tree(path, path.parent, 'release')
        deleted.append(name)
    return deleted


def duplicate_pairs(directory):
    archives = []
    for path in sorted(directory.glob('*.zip')):
        if path.is_symlink() or path.name.endswith('.notes.zip'): continue
        try:
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
                if len(names) != len(set(names)) or 'portfolio.sqlite' not in names or 'manifest.json' not in names: continue
                manifest = json.loads(archive.read('manifest.json'))
                database = archive.read('portfolio.sqlite')
                if archive.testzip() is not None or hashlib.sha256(database).hexdigest() != manifest.get('sha256'): continue
                hashes = {name: hashlib.sha256(archive.read(name)).hexdigest() for name in names if name not in ('portfolio.sqlite', 'manifest.json')}
                if hashes != manifest.get('note_files', {}): continue
                archives.append((path, manifest['sha256'], hashes))
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            continue
    for database in sorted(directory.glob('manual-*.sqlite')):
        notes = database.with_suffix('.notes.zip')
        if database.is_symlink() or notes.is_symlink() or not notes.is_file(): continue
        try:
            with zipfile.ZipFile(notes) as archive:
                if archive.testzip() is not None: continue
                hashes = {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()}
            checksum = file_hash(database)
            witness = next((p for p, db_hash, note_hashes in archives if db_hash == checksum and note_hashes == hashes), None)
            if witness: yield database, notes, witness
        except (OSError, zipfile.BadZipFile):
            continue


def verification_time(value):
    try:
        timestamp = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        raise DomainError('验收完成时间必须是带时区的 ISO 8601 日期时间') from None
    if timestamp.utcoffset() is None:
        raise DomainError('验收完成时间必须包含时区')
    return timestamp


def read_verification_rounds(root):
    registry = safe_path(root, 'local/work/.verification-rounds.json')
    if not registry.exists():
        return {}
    try:
        data = json.loads(registry.read_text())
    except (OSError, ValueError) as exc:
        raise DomainError('无法读取验收批次登记') from exc
    if not isinstance(data, dict) or data.get('format') != 1 or not isinstance(data.get('rounds'), dict):
        raise DomainError('验收批次登记格式不受支持')
    rounds = data['rounds']
    for batch in rounds.values():
        if not isinstance(batch, dict) or not isinstance(batch.get('outputs'), dict):
            raise DomainError('验收批次缺少产物登记')
        verification_time(batch.get('finished_at'))
        for fingerprint in batch['outputs'].values():
            if not isinstance(fingerprint, dict) or not isinstance(fingerprint.get('bytes'), int) or not isinstance(fingerprint.get('sha256'), str):
                raise DomainError('验收产物缺少内容校验值')
    return rounds


def verification_path(root, path):
    relative = Path(path)
    if relative.is_absolute() or not relative.parts or relative.parts[0].startswith('.'):
        raise DomainError('验收路径必须是 local/work 下的可见子目录')
    if any(part.startswith('.') for part in relative.parts):
        raise DomainError('验收路径不能包含隐藏目录或上级目录')
    path = safe_path(root, (Path('local/work') / relative).as_posix())
    work = root / 'local/work'
    for directory in (path, *path.parents):
        if directory == work:
            break
        metadata = directory / '.git'
        if metadata.exists() or metadata.is_symlink():
            raise DomainError('验收产物不能位于 Git 工作区内')
    return path


def check_verification_output(path):
    """Accept only isolated output produced by the synthetic browser verifier."""
    if not path.is_dir():
        raise DomainError(f'找不到验收输出目录：{path.name}')
    children = list(path.iterdir())
    allowed = {'passed.json', 'source-check.json', '.DS_Store'}
    cases = [item for item in children if item.is_dir()]
    if not cases or any(item.is_symlink() or (not item.is_dir() and item.name not in allowed) for item in children):
        raise DomainError(f'验收目录含其他材料，请单独登记纯验收输出：{path.name}')
    marker = path / 'passed.json'
    if not marker.is_file() or not (path / 'source-check.json').is_file():
        raise DomainError(f'验收目录缺少完整回归结果：{path.name}')
    passed = json.loads(marker.read_text())
    if not isinstance(passed, dict) or any(passed.get(key) is not True for key in ('unit', 'source', 'notes', 'browser')):
        raise DomainError(f'验收目录没有通过标记：{path.name}')

    synthetic_cases = set()
    for case in cases:
        log = case / 'server.log'
        if case.name.startswith('.') or not log.is_file() or log.is_symlink():
            raise DomainError(f'验收场景缺少可核对的日志：{case.name}')
        if b'synthetic-' in log.read_bytes():
            synthetic_cases.add(case.name)
    if not synthetic_cases:
        raise DomainError(f'无法确认是合成账本验收：{path.name}')

    for directory, dirs, files in os.walk(path, followlinks=False):
        for name in dirs + files:
            entry = Path(directory) / name
            if entry.is_symlink() or name in ('.git', '.environment.json', '.synthetic-fixture') or (name in dirs and name.startswith('.')):
                raise DomainError(f'验收输出含受保护内容：{path.name}')
            if name in dirs or name == '.DS_Store' or (entry.is_file() and entry.suffix in VERIFICATION_FILES):
                continue
            if entry.relative_to(path).as_posix() == 'acceptance/browser-results/backup.zip' and 'acceptance' in synthetic_cases:
                continue
            raise DomainError(f'验收输出含未识别的文件：{path.name}')


def register_verification(root, round_id, finished_at, paths):
    if not ROUND_ID.fullmatch(round_id):
        raise DomainError('批次 ID 应由小写字母、数字和连字符组成')
    timestamp = verification_time(finished_at)
    rounds = read_verification_rounds(root)
    batch = rounds.setdefault(round_id, {'finished_at': finished_at, 'outputs': {}})
    for name in paths:
        path = verification_path(root, name)
        key = path.relative_to(root / 'local/work').as_posix()
        for other_id, other_batch in rounds.items():
            for other in other_batch['outputs']:
                if key == other and round_id == other_id:
                    continue
                if key == other or key.startswith(other + '/') or other.startswith(key + '/'):
                    raise DomainError(f'验收路径与已登记的批次 {other_id} 重叠')
        check_verification_output(path)
        batch['outputs'][key] = inventory(path)
    if timestamp > verification_time(batch['finished_at']):
        batch['finished_at'] = finished_at
    return {'format': 1, 'rounds': rounds}


def make_plan(workspace, *, verification_only=False):
    root = Path(workspace).resolve()
    runtime_dir, backups = cleanup_locations(root, 'production')
    keep, known, deployed = retained_releases(root, runtime_dir, backups)
    candidates = []

    def add(path, kind, witness=None, expected=None):
        relative = path.relative_to(root).as_posix()
        path = safe_path(root, relative)
        if not path.exists(): return
        content = inventory(path)
        if expected is not None and expected != content:
            return
        item = {'path': relative, 'kind': kind, **content}
        if witness:
            item.update(witness=witness.relative_to(root).as_posix(), witness_sha256=file_hash(witness))
        candidates.append(item)

    work = root / 'local/work'
    rounds = read_verification_rounds(root)
    latest = sorted(rounds, key=lambda key: (verification_time(rounds[key]['finished_at']), key), reverse=True)
    keep_rounds = latest[:VERIFICATION_RETENTION_COUNT]
    registered = set()
    for path in retired_paths(work, RETIRED_VERIFICATION):
        add(path, 'retired_verification')
    for batch in latest:
        for name, expected in rounds[batch]['outputs'].items():
            path = verification_path(root, name)
            registered.add(path)
            if batch not in keep_rounds and path.relative_to(work).parts[0] not in keep:
                add(path, 'expired_verification', expected=expected)

    if not verification_only:
        for path in sorted(root.glob('local/work/*/native/module-cache')):
            if not any(parent in registered for parent in path.parents):
                add(path, 'compiler_cache')
        for path in retired_paths(root / 'runtime/releases', RETIRED_RELEASE):
            add(path, 'retired_release')
        for name in sorted(known - keep):
            add(root / 'runtime/releases' / name, 'inactive_release')
        for name in sorted((known | deployed) - keep):
            path = work / name
            if (path / 'passed.json').is_file() and not any(path == p or path in p.parents for p in registered):
                add(path, 'superseded_verification')
        for location in ('runtime/data/backups', 'local/dev/data/backups'):
            directory = safe_path(root, location)
            if directory.is_dir():
                for database, notes, witness in duplicate_pairs(directory):
                    add(database, 'duplicate_manual_backup', witness)
                    add(notes, 'duplicate_manual_backup', witness)
    paths = {Path(item['path']) for item in candidates}
    candidates = [item for item in candidates if not any(parent in paths for parent in Path(item['path']).parents)]
    return {'format': 1, 'created_at': now(), 'workspace': str(root),
            'scope': 'verification' if verification_only else 'all',
            'kept_releases': sorted(keep), 'kept_verification_rounds': keep_rounds, 'candidates': candidates}


def apply_plan(workspace, plan):
    root = Path(workspace).resolve()
    if plan.get('format') != 1 or plan.get('workspace') != str(root):
        raise DomainError('清单版本或所属工作区不匹配')
    scope = plan.get('scope', 'all')
    if scope == 'task-archive':
        from scripts.work_archive import apply_task_archive
        return apply_task_archive(root, plan)
    if scope not in ('all', 'verification'):
        raise DomainError('清理清单范围不受支持')
    runtime_dir, _ = cleanup_locations(root, 'production')
    with LedgerProcessLock(runtime_dir):
        live = make_plan(root, verification_only=scope == 'verification')
        current = {r['path']: r for r in live['candidates']}
        requested = plan.get('candidates', [])
        if len({r['path'] for r in requested}) != len(requested):
            raise DomainError('清单含重复路径')
        # Validate the whole plan before removing its first file. A changed
        # current release, witness backup or candidate invalidates the plan.
        for item in requested:
            if current.get(item['path']) != item:
                raise DomainError('清理清单已变化，请重新生成和核对；未执行删除')
        deleted = []
        for item in requested:
            path = safe_path(root, item['path'])
            if inventory(path) != {k: item[k] for k in ('sha256', 'bytes')}:
                raise DomainError('候选内容在清理期间变化，已停止后续删除')
            if item['kind'] == 'inactive_release':
                remove_tree(path, path.parent, 'release')
            elif item['kind'] == 'expired_verification':
                remove_tree(path, root / 'local/work', 'verification')
            elif path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            deleted.append(item['path'])
        return {'deleted': deleted, 'bytes': sum(r['bytes'] for r in requested),
                'kept_releases': live['kept_releases'], 'kept_verification_rounds': live['kept_verification_rounds']}
