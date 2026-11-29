"""Archive completed local work with an independently checked deletion plan."""

import json
import os
import re
import shutil
from hashlib import sha256
from pathlib import Path

from backend.common import DomainError, now
from backend.environment import LedgerProcessLock
from scripts.storage_cleanup import (
    VERIFICATION_RETENTION_COUNT, cleanup_locations, file_hash, inventory,
    read_verification_rounds, retained_releases, safe_path, verification_time,
)


PLAN_SCOPE = 'task-archive'
IMAGES = {'.png', '.jpg', '.jpeg', '.webp'}
MARKUP = {'.md', '.html'}
DATABASE = re.compile(r'\.(?:sqlite3?|db)(?:-(?:wal|shm|journal))?$', re.I)
ROUTINE_LOG = re.compile(r'^(?:build|unit|test|verify|verification|regression|browser|commit|push|npm|pip)(?:[-_.].*)?\.log$', re.I)
FAILURE = re.compile(rb'Traceback|FAILED \(|(?:^|\n)(?:FAIL|ERROR)(?:\s|:)|\[P[01]\]', re.I)


def archive_location(root, relative):
    path = safe_path(root, relative)
    if path.parent != root/'materials' or path.name.startswith('.'):
        raise DomainError('归档必须是 materials 下的一级目录')
    return path


def task_location(root, name):
    if not isinstance(name, str) or not name or name.startswith('.') or Path(name).name != name:
        raise DomainError('任务必须是 local/work 下的一级目录名')
    return safe_path(root, f'local/work/{name}')


def protected_tasks(root, runtime_dir, backups):
    rounds = read_verification_rounds(root)
    latest = sorted(rounds, key=lambda k: (verification_time(rounds[k]['finished_at']), k), reverse=True)
    keep, _, _ = retained_releases(root, runtime_dir, backups)
    keep.update(Path(p).parts[0] for key in latest[:VERIFICATION_RETENTION_COUNT] for p in rounds[key]['outputs'])

    work = root/'local/work'
    dev_runtime, _ = cleanup_locations(root, 'dev')
    for directory in (runtime_dir, dev_runtime):
        record = directory/'server.json'
        if not record.is_file():
            continue
        state = json.loads(record.read_text())
        for key in ('root', 'data_directory'):
            value = state.get(key)
            if isinstance(value, str) and Path(value).is_absolute():
                path = Path(value).resolve()
                if path != work and path.is_relative_to(work):
                    keep.add(path.relative_to(work).parts[0])

    # A dev entry point is a live dependency even when its server is stopped.
    task_names = [path.name for path in work.iterdir() if path.is_dir()] if work.is_dir() else []
    for launcher in (root/'local/dev').glob('*.command'):
        if not launcher.is_file():
            continue
        text = launcher.read_text(errors='replace')
        keep.update(name for name in task_names
                    if re.search(re.escape(f'local/work/{name}') + r"""(?=$|[/\s'";&])""", text))
    return keep


def task_files(path):
    files = []
    for directory, dirs, names in os.walk(path, followlinks=False):
        parent = Path(directory)
        for name in dirs + names:
            child = parent/name
            if child.is_symlink() or name == '.git' or DATABASE.search(name):
                raise DomainError(f'任务含源码工作区、链接或独立账本，需保留原位：{path.name}')
            if name in names and not child.is_file():
                raise DomainError(f'任务含特殊文件，需保留原位：{path.name}')
        files.extend(parent/name for name in names)
    return sorted(files)


def synthetic_case(path, task):
    for directory in path.parents:
        if directory == task.parent:
            break
        log = directory/'server.log'
        if (directory.parent/'source-check.json').is_file() and log.is_file():
            return b'synthetic-' in log.read_bytes()
    return False


def disposal_reason(file, task, referenced):
    if file.name == '.DS_Store' or (file.suffix == '.pyc' and '__pycache__' in file.parts):
        return 'cache'
    if file.name in referenced:
        return None
    if file.suffix == '.log' and (ROUTINE_LOG.fullmatch(file.name) or
                                  (file.name == 'server.log' and synthetic_case(file, task))):
        return None if FAILURE.search(file.read_bytes()) else 'routine_log'
    if file.suffix.lower() in IMAGES and synthetic_case(file, task):
        return 'synthetic_screenshot'
    return None


def markup_references(files):
    markup = [file.read_text(errors='replace') for file in files if file.suffix.lower() in MARKUP
              and file.stat().st_size <= 2 * 1024 * 1024]
    return {file.name for file in files if any(file.name in text for text in markup)}


def prepare_task_archive(workspace, relative, names):
    root = Path(workspace).resolve()
    archive = archive_location(root, relative)
    summary = safe_path(root, (archive/'summary.md').relative_to(root))
    evidence = archive/'evidence'
    manifest = archive/'task-cleanup-plan.json'
    if not summary.is_file() or not summary.read_text().strip():
        raise DomainError('请先在归档目录准备 summary.md')
    if evidence.exists() or evidence.is_symlink() or manifest.exists() or manifest.is_symlink():
        raise DomainError('归档目录已有证据或清理计划，请使用新的归档目录')
    runtime_dir, backups = cleanup_locations(root, 'production')
    with LedgerProcessLock(runtime_dir):
        protected = protected_tasks(root, runtime_dir, backups)
        if not names or len(set(names)) != len(names):
            raise DomainError('请提供不重复的任务目录名')
        tasks = {}
        for name in sorted(names):
            path = task_location(root, name)
            if name in protected or not path.is_dir():
                raise DomainError(f'任务属于保留范围或不存在：{name}')
            tasks[path] = task_files(path)

        evidence.mkdir(mode=0o700)
        snapshots, omitted, images = [], {}, {}
        for task, files in tasks.items():
            snapshot = {'task': task.name, **inventory(task)}
            referenced = markup_references(files)
            target = evidence/task.name
            target.mkdir()
            for file in files:
                rel = file.relative_to(task)
                reason = disposal_reason(file, task, referenced)
                key = f'{task.name}/{rel.as_posix()}'
                if reason:
                    omitted[key] = reason
                    continue
                destination = target/rel
                destination.parent.mkdir(parents=True, exist_ok=True)
                digest = file_hash(file)
                if file.suffix.lower() in IMAGES and digest in images:
                    os.link(images[digest], destination)
                    omitted[key] = 'duplicate_linked'
                else:
                    shutil.copy2(file, destination)
                    if file.suffix.lower() in IMAGES:
                        images[digest] = destination
                if file_hash(destination) != digest:
                    raise DomainError(f'归档证据校验失败：{key}')
            if inventory(task) != {k: snapshot[k] for k in ('sha256', 'bytes')}:
                raise DomainError(f'任务在归档期间发生变化：{task.name}')
            snapshots.append(snapshot)

        plan = {'format': 1, 'scope': PLAN_SCOPE, 'workspace': str(root), 'created_at': now(),
                'archive': relative, 'summary_sha256': file_hash(summary),
                'evidence': inventory(evidence), 'tasks': snapshots, 'omitted': omitted}
        # Exclusive creation ensures that a partially built archive cannot be
        # mistaken for a reviewed, reusable cleanup plan.
        with manifest.open('x') as handle:
            json.dump(plan, handle, ensure_ascii=False, indent=2)
        return {'plan': str(manifest), 'tasks': len(snapshots), 'classified_files': len(omitted)}


def retired_task(root, archive, task):
    key = f'{archive.relative_to(root)}\n{task.name}'
    digest = sha256(key.encode()).hexdigest()[:32]
    return safe_path(root, f'local/work/.rotation-trash-task-{digest}')


def apply_task_archive(root, plan):
    archive = archive_location(root, plan['archive'])
    evidence = safe_path(root, (archive/'evidence').relative_to(root))
    summary = safe_path(root, (archive/'summary.md').relative_to(root))
    stored_plan = safe_path(root, (archive/'task-cleanup-plan.json').relative_to(root))
    runtime_dir, backups = cleanup_locations(root, 'production')
    with LedgerProcessLock(runtime_dir):
        if json.loads(stored_plan.read_text()) != plan or file_hash(summary) != plan['summary_sha256'] or inventory(evidence) != plan['evidence']:
            raise DomainError('任务归档或摘要已变化，请重新核对；未清理')
        protected = protected_tasks(root, runtime_dir, backups)
        tasks, interrupted, already_absent = [], [], []
        for item in plan['tasks']:
            task = task_location(root, item['task'])
            retired = retired_task(root, archive, task)
            if task.name in protected:
                raise DomainError(f'任务进入保留范围：{task.name}；未清理')
            if retired.exists():
                if task.exists() or not retired.is_dir():
                    raise DomainError(f'任务清理暂存冲突：{task.name}；未清理')
                interrupted.append((task.name, retired))
                continue
            if not task.exists():
                already_absent.append(task.name)
                continue
            if inventory(task) != {k: item[k] for k in ('sha256', 'bytes')}:
                raise DomainError(f'任务已变化或进入保留范围：{task.name}；未清理')
            files = task_files(task)
            referenced = markup_references(files)
            for file in files:
                key = file.relative_to(root/'local/work').as_posix()
                target = safe_path(root, (evidence/key).relative_to(root))
                if target.is_file() and file_hash(target) == file_hash(file):
                    continue
                if not target.exists() and disposal_reason(file, task, referenced) == plan['omitted'].get(key) and key in plan['omitted']:
                    continue
                raise DomainError(f'归档缺少证据或清理依据已变化：{key}；未清理')
            tasks.append((task, retired, item))
        for _, retired in interrupted:
            shutil.rmtree(retired)
        for task, retired, item in tasks:
            if inventory(task) != {k: item[k] for k in ('sha256', 'bytes')}:
                raise DomainError(f'任务在清理期间发生变化：{task.name}')
            task.rename(retired)
            shutil.rmtree(retired)
        return {'archived': [task.name for task, _, _ in tasks] + [name for name, _ in interrupted],
                'already_absent': already_absent, 'archive': str(archive)}
