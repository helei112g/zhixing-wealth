import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
import zlib
from datetime import date
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.responses import FileResponse
from backend import backup_archive
from backend.app import create_app
from backend.common import DomainError, json_dumps
from backend.environment import LedgerProcessLock, claim_environment
from backend.ledger import Market
from backend.migration import SCHEMA, migrate, schema_version
from backend.service import Service
from backend.store import JOB_HISTORY_LIMIT, Store
from scripts.storage_cleanup import apply_plan, make_plan, register_verification, rotate_deployed_releases
from scripts.work_archive import prepare_task_archive


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(claim_environment(self.root / 'data', 'dev'))
        self.service = Service(self.store)
        self.portfolio = self.service.save_portfolio({'name': '合成存储验证', 'planned_amount': '10000', 'start_date': '2024-01-01'})
        self.trade = self.service.save_event({'portfolio_id': self.portfolio['id'], 'kind': 'BUY',
            'date': '2024-01-02', 'instrument': {'market': 'US', 'code': 'VTI'},
            'quantity': '1', 'gross_amount': '100', 'fx_rate': '6.9'})
        self.iid = self.trade['instrument_id']

    def tearDown(self): self.temp.cleanup()

    def quote(self, price='100', **extra):
        return {'date': '2024-01-02', 'price': price, 'source': 'synthetic', **extra}

    def test_identical_sync_is_idempotent_but_a_b_a_is_a_correction(self):
        self.assertEqual(self.service.cache_prices(self.iid, [self.quote(), self.quote()]), {'saved': 1, 'unchanged': 1})
        audits = self.service.revisions('price', self.iid)
        self.assertEqual(self.service.cache_prices(self.iid, [self.quote(fetched_at='different')]), {'saved': 0, 'unchanged': 1})
        self.assertEqual(audits, self.service.revisions('price', self.iid))
        for row in [self.quote('101'), self.quote(), self.quote(source='other source'), self.quote(kind='adjusted')]:
            self.assertEqual(self.service.cache_prices(self.iid, [row])['saved'], 1)
        self.assertEqual(len(self.store.state()['prices']), 5)
        self.assertEqual(Market(self.store.state()).price(self.iid, '2024-01-02')['source'], 'other source')
        self.assertEqual(self.store.state()['events'][0]['fx_rate'], '6.9')

    def legacy(self):
        note = self.service.notes.save(self.portfolio['id'], self.iid, {'title': '合成笔记', 'body': '合成历史正文', 'expected_revision': self.store.state()['revision']})
        with self.store.connection() as db:
            for n, row in enumerate([self.quote(), self.quote(), self.quote('101'), self.quote(),
                                     self.quote(source='other'), self.quote(manual=True), self.quote(manual=True)]):
                row = dict(row, instrument_id=self.iid, kind='raw', manual=row.get('manual', False), fetched_at=str(n))
                db.execute('INSERT INTO prices(instrument_id,date,kind,manual,data) VALUES (?,?,?,?,?)',
                           (self.iid, row['date'], 'raw', int(row['manual']), json_dumps(row)))
            db.execute('DROP TABLE holding_labels')
            db.execute('CREATE INDEX fx_scope ON fx(currency,date)')
            for table in ('research_heads','research_snapshots','research_indices','research_meta','research_price_chunks','data_update_tasks','data_update_policies','data_update_receipts'):
                db.execute('DROP TABLE IF EXISTS '+table)
            from tests.waterlevel_fixtures import drop_tables
            drop_tables(db)
            db.execute('DROP TABLE IF EXISTS family_expense_plans'); db.execute('DROP TABLE IF EXISTS family_expense_months')
            db.execute("UPDATE meta SET value='6' WHERE key='schema'")
            db.execute("UPDATE alembic_version SET version_num='0005_family_income'")
            db.commit()
        return note

    def test_schema6_migration_preserves_effective_series_business_manual_and_notes(self):
        self.legacy()
        from backend.storage_audit import capture, verify
        audit_before = capture(self.store.directory)
        before = self.store.state()
        effective = Market(before).price(self.iid, '2024-01-02')
        note_hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.store.directory / 'notes').rglob('*.md')}
        self.assertTrue(migrate(self.store.path))
        self.assertFalse(migrate(self.store.path))
        self.assertTrue(verify(audit_before, capture(self.store.directory))['equivalent'])
        after = self.store.state()
        self.assertEqual(len(after['prices']), 5)
        self.assertEqual(Market(after).price(self.iid, '2024-01-02'), effective)
        for key in before:
            if key not in ('prices', 'revision'): self.assertEqual(after[key], before[key], key)
        self.assertEqual(note_hashes, {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.store.directory / 'notes').rglob('*.md')})
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM prices WHERE manual=1').fetchone()[0], 2)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='fx_scope'").fetchone())
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_schema6_failure_rolls_back_then_old_backup_restores(self):
        self.legacy()
        from backend import migration
        actual = migration.command.upgrade
        def fail(*args, **kwargs):
            actual(*args, **kwargs)
            raise RuntimeError('synthetic failure after migration')
        with patch.object(migration.command, 'upgrade', side_effect=fail):
            with self.assertRaises(RuntimeError): migrate(self.store.path)
        self.assertEqual(schema_version(self.store.path), 6)
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM prices').fetchone()[0], 7)
            self.assertIsNotNone(db.execute("SELECT name FROM sqlite_master WHERE name='fx_scope'").fetchone())
        old = self.store.backup('synthetic-old')
        with zipfile.ZipFile(old.with_suffix('.notes.zip')) as z:
            notes = {name: z.read(name) for name in z.namelist()}
        target = Store(claim_environment(self.root / 'restored', 'dev'))
        target.restore(old.read_bytes(), notes)
        self.assertEqual(schema_version(target.path), SCHEMA)
        self.assertEqual(len(target.state()['prices']), 5)
        self.assertEqual(target.state()['events'], self.store.state()['events'])

    def test_bad_batch_rolls_back_quotes_and_audit(self):
        self.service.cache_prices(self.iid, [self.quote()])
        before = self.store.state()
        with self.assertRaises(DomainError):
            self.service.cache_prices(self.iid, [self.quote('102'), self.quote('-1')])
        self.assertEqual(self.store.state(), before)

    def test_jobs_limit_protects_running_and_uses_start_order(self):
        for n in range(JOB_HISTORY_LIMIT + 7):
            self.store.save_job({'id': str(n), 'started_at': f'2024-01-{n % 28 + 1:02d}T10:00:00', 'status': 'error' if n % 2 else 'complete'})
        self.store.save_job({'id': 'active', 'started_at': '1900-01-01T00:00:00', 'status': 'running'})
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], JOB_HISTORY_LIMIT)
            self.assertIsNotNone(db.execute("SELECT id FROM jobs WHERE id='active'").fetchone())
        self.assertEqual(len(self.store.jobs()), 20)
        self.store.recover_jobs()
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], JOB_HISTORY_LIMIT)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE json_extract(data,'$.status')='running'").fetchone()[0], 0)

    def test_startup_marks_interruption_and_api_exposes_policy(self):
        self.store.save_job({'id': 'interrupted', 'started_at': '2024-01-01', 'status': 'running', 'trigger': 'startup'})
        with TestClient(create_app(self.store.directory, testing=True, auto_sync=False)) as client:
            job = client.get('/api/jobs').json()['jobs'][0]
            self.assertEqual(job['status'], 'error'); self.assertTrue(job['interrupted'])
            self.assertEqual(job['trigger'], 'startup')
            self.assertEqual(client.get('/api/capabilities').json()['storage']['jobs_finished_retained'], 20)
            self.assertEqual(client.get('/api/capabilities').json()['storage']['jobs_visible'], 5)
            self.assertEqual(client.get('/api/capabilities').json()['storage']['jobs_total_retained'], 20)
            self.assertIn('最多保存20条', client.get('/api/openapi.json').json()['paths']['/api/jobs']['get']['description'])

    def test_startup_trims_old_history_without_changing_business_data(self):
        before = self.store.state()
        with self.store.connection() as db:
            for n in range(200):
                db.execute('INSERT INTO jobs VALUES (?,?)', (str(n), json_dumps({
                    'id': str(n), 'started_at': '2024-01-01',
                    'status': 'running' if n == 199 else 'complete'})))
            db.commit()
        self.store.recover_jobs()
        self.assertEqual([j['id'] for j in self.store.jobs()], [str(n) for n in range(199, 179, -1)])
        self.assertTrue(self.store.jobs()[0]['interrupted'])
        self.assertEqual(self.store.state(), before)

    def test_running_jobs_take_slots_without_being_evicted(self):
        for n in range(25):
            self.store.save_job({'id': str(n), 'started_at': '2024-01-01', 'status': 'running'})
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 25)
        # An abnormal surplus of active jobs is protected until completion/recovery.
        for n in range(6):
            self.store.save_job({'id': str(n), 'started_at': '2024-01-01', 'status': 'complete'})
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 20)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE json_extract(data,'$.status')='running'").fetchone()[0], 19)

    def test_export_keeps_one_compressed_full_backup_and_roundtrips(self):
        self.service.notes.save(self.portfolio['id'], self.iid, {'title': '合成笔记', 'body': '合成正文', 'expected_revision': self.store.state()['revision']})
        exported = self.service.backup_download()
        saved = list(self.store.backups.glob('manual-*.zip'))
        self.assertEqual(len(saved), 1); self.assertEqual(saved[0].read_bytes(), exported)
        self.assertFalse(list(self.store.backups.glob('manual-*.sqlite')))
        again = self.service.backup_download()
        self.assertEqual(len(list(self.store.backups.glob('manual-*.zip'))), 2)
        target = Service(Store(claim_environment(self.root / 'roundtrip', 'dev')))
        target.restore(again)
        self.assertEqual(target.store.state()['events'], self.store.state()['events'])
        self.assertEqual(len(target.notes.list(self.portfolio['id'], self.iid)['items']), 1)

    def test_export_disk_failure_preserves_uncompressed_recovery_pair(self):
        with patch('backend.service.os.link', side_effect=OSError('synthetic disk failure')):
            with self.assertRaises(OSError): self.service.backup_download()
        files = list(self.store.backups.glob('manual-*.sqlite'))
        self.assertEqual(len(files), 1); self.assertTrue(files[0].with_suffix('.notes.zip').is_file())
        self.assertFalse(list(self.store.backups.glob('*.pending-*')))

    def test_automatic_backups_rotate_complete_pairs_by_saved_date(self):
        dates = ('2040-01-02', '2040-02-01', '2040-02-11', '2040-03-01')
        for date in dates:
            saved = self.store.backup(f'auto-{date}', once=True)
            self.assertEqual(self.store.backup(f'auto-{date}', once=True), saved)
        groups = backup_archive.daily_backup_groups(self.store.backups)
        self.assertEqual(list(groups), list(reversed(dates[1:])))
        self.assertTrue(all(len(pair) == 2 for pair in groups.values()))
        for suffix in ('.sqlite', '.notes.zip'):
            self.assertFalse((self.store.backups / f'auto-{dates[0]}{suffix}').exists())

    def test_manual_rotation_preserves_active_download_until_finished(self):
        active = self.service.export_backup(for_download=True)
        offline = self.store.backups / 'full-2040-01-02T12-00-00+08-00.zip'
        offline.write_bytes(active.read_bytes())
        newest = {self.service.export_backup() for _ in range(3)}
        self.assertEqual(set(backup_archive.manual_archives(self.store.backups)), newest | {active})
        self.service.finish_backup_download(active)
        self.assertEqual(set(backup_archive.manual_archives(self.store.backups)), newest)

    def test_legacy_corrupt_daily_backup_does_not_displace_valid_pairs(self):
        self.service.notes.save(self.portfolio['id'], self.iid, {
            'title': '合成笔记', 'body': '保留此正文', 'expected_revision': self.store.state()['revision'],
        })
        dates = ('2040-01-01', '2040-01-02', '2040-01-03', '2040-01-04')
        with patch.object(backup_archive, 'BACKUP_RETENTION_COUNT', 5):
            for date in dates[:3]:
                corrupt = self.store.backup(f'auto-{date}', once=True)
        corrupt.with_suffix('.notes.zip').write_bytes(b'')

        restarted = Store(self.store.directory)
        restarted.backup(f'auto-{dates[3]}', once=True)
        self.assertEqual(list(backup_archive.daily_backup_groups(restarted.backups)),
                         [dates[3], dates[1], dates[0]])
        rebuilt = restarted.backup(f'auto-{dates[2]}', once=True)
        self.assertNotEqual(rebuilt, corrupt)
        self.assertTrue(backup_archive.valid_daily_backup(rebuilt))

    def test_interrupted_daily_publication_is_retried_after_restart(self):
        label = 'auto-2040-01-02'
        with patch('backend.store.os.replace', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.store.backup(label, once=True)
        self.assertNotIn('2040-01-02', backup_archive.daily_backup_groups(self.store.backups))
        self.assertTrue((self.store.backups / f'{label}.notes.zip.pending').is_file())

        rebuilt = Store(self.store.directory).backup(label, once=True)
        self.assertEqual(rebuilt.name, f'{label}.sqlite')
        self.assertTrue(backup_archive.valid_daily_backup(rebuilt))
        self.assertFalse(list(self.store.backups.glob('*.pending')))

    def test_legacy_backup_decompression_error_does_not_block_daily_write(self):
        label = 'auto-2040-01-02'
        archived = self.store.backup(label, once=True)
        unreadable_notes = archived.with_suffix('.notes.zip')
        unreadable_notes.touch()
        test_zip = zipfile.ZipFile.testzip

        def fail_on_old_notes(archive):
            if archive.filename == str(unreadable_notes):
                raise zlib.error('synthetic backup decompression failure')
            return test_zip(archive)

        restarted = Store(self.store.directory)
        with patch.object(zipfile.ZipFile, 'testzip', fail_on_old_notes), \
                patch('backend.store.today', return_value=date(2040, 1, 2)):
            with restarted.transaction() as db:
                db.execute("INSERT INTO meta VALUES ('synthetic_rotation_probe', 'ok')")
            self.assertNotEqual(restarted.backup(label, once=True), archived)
            self.assertTrue(restarted.backup('auto-2040-01-03', once=True).is_file())

    def test_rotation_retry_recovers_uncommitted_group_and_committed_trash(self):
        for stage in ('first_move', 'committed'):
            with self.subTest(stage=stage):
                dates = ('2040-01-01', '2040-01-02', '2040-01-03', '2040-01-04')
                with patch.object(backup_archive, 'BACKUP_RETENTION_COUNT', 5):
                    for date in dates:
                        newest = self.store.backup(f'auto-{date}', once=True)
                oldest = self.store.backups / f'auto-{dates[0]}.sqlite'
                rename = Path.rename

                def stop_after_one_move(path, target):
                    result = rename(path, target)
                    if path == oldest:
                        raise SystemExit
                    return result

                failure = (patch.object(Path, 'rename', stop_after_one_move) if stage == 'first_move'
                           else patch.object(backup_archive.shutil, 'rmtree', side_effect=SystemExit))
                with failure, self.assertRaises(SystemExit):
                    backup_archive.prune_daily_backups(self.store.backups, newest)
                self.assertTrue(list(self.store.backups.glob('.rotation-*')))

                Store(self.store.directory).backup(f'auto-{dates[3]}', once=True)
                self.assertEqual(list(backup_archive.daily_backup_groups(self.store.backups)),
                                 list(reversed(dates[1:])))
                self.assertFalse(list(self.store.backups.glob('.rotation-*')))
                self.assertFalse(oldest.exists())
                self.assertFalse(oldest.with_suffix('.notes.zip').exists())

    def test_read_only_or_deployment_guard_blocks_persistent_backup(self):
        before = {self.service.export_backup() for _ in range(3)}
        runtime = self.root / 'runtime'
        runtime.mkdir()
        guard = runtime / 'deployment-guard.json'
        cases = (
            dict(read_only=True),
            dict(deployment_guard_path=guard),
        )
        guard.touch()
        for options in cases:
            with self.subTest(options=options), TestClient(
                    create_app(self.store.directory, testing=True, auto_sync=False, **options)) as client:
                for path in ('/api/backup', '/api/backup?persist_only=true'):
                    self.assertEqual(client.get(path).status_code, 503)
                self.assertEqual(set(backup_archive.manual_archives(self.store.backups)), before)

    def test_download_finishing_during_deployment_releases_lease_without_pruning(self):
        runtime = self.root / 'runtime'
        runtime.mkdir()
        guard = runtime / 'deployment-guard.json'
        app = create_app(self.store.directory, testing=True, auto_sync=False, deployment_guard_path=guard)
        send_file = FileResponse.__call__

        async def simulate_deployment_start(response, scope, receive, send):
            with LedgerProcessLock(runtime):
                guard.touch()
                await send_file(response, scope, receive, send)

        with TestClient(app) as client, \
                patch.object(FileResponse, '__call__', simulate_deployment_start), \
                patch.object(backup_archive, 'prune_manual_archives',
                             wraps=backup_archive.prune_manual_archives) as prune:
            self.assertEqual(client.get('/api/backup').status_code, 200)
            self.assertEqual(prune.call_count, 1)
            self.assertEqual(app.state.service.active_backup_downloads, set())


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        (self.root / 'runtime/releases').mkdir(parents=True)
        for n, schema in enumerate([3, 3, 6, 6, 7, 7, 7]):
            p = self.root / 'runtime/releases' / f'v{n}'; p.mkdir()
            (p / 'release.json').write_text(json.dumps({'release': p.name, 'schema': schema, 'built_at': str(n), 'checks': {'browser': True}}))
            work = self.root / 'local/work' / p.name; work.mkdir(parents=True)
            (work / 'screenshot.png').write_bytes(b'synthetic')
            (work / 'passed.json').write_text('{"browser":true}')
        (self.root / 'runtime/current').symlink_to('releases/v6')
        (self.root / 'runtime/last-deployment.json').write_text(json.dumps({'previous': 'v2'}))
        self.cache = self.root / 'local/work/synthetic/native/module-cache'; self.cache.mkdir(parents=True)
        (self.cache / 'cache').write_bytes(b'rebuildable')

    def tearDown(self): self.temp.cleanup()

    def test_retains_four_releases_with_current_and_predecessor(self):
        plan = make_plan(self.root)
        self.assertEqual(set(plan['kept_releases']), {'v2', 'v4', 'v5', 'v6'})
        self.assertTrue(self.cache.exists())
        report = apply_plan(self.root, plan)
        self.assertIn('runtime/releases/v0', report['deleted'])
        self.assertTrue((self.root / 'runtime/current/release.json').is_file())
        self.assertTrue((self.root / 'local/work/v6/screenshot.png').is_file())
        self.assertFalse(self.cache.exists())

    def test_rotates_deployed_packages_and_preserves_recent_backup_endpoints(self):
        runtime = self.root / 'runtime/.runtime'
        backups = self.root / 'runtime/data/backups'
        runtime.mkdir()
        backups.mkdir(parents=True)
        (self.root / 'runtime/last-deployment.json').write_text(json.dumps({'release': 'v6', 'previous': 'v3'}))
        endpoints = [('v0','v1'), ('v1','v2'), ('v2','v3'), ('v3','v6')]
        for day, (previous, release) in enumerate(endpoints, 1):
            label = f'2040-01-0{day}T12-00-00+08-00-00000000'
            before = backups / f'protected-before-deployment-{label}.zip'
            after = backups / f'protected-after-deployment-{label}.zip'
            for p in (before, after):
                p.touch()
            (runtime/f'deployment-{label}.json').write_text(json.dumps({
                'status': 'verified', 'previous': previous, 'release': release,
                'before_backup': {'backup': str(before)}, 'after_backup': {'backup': str(after)},
            }))

        self.assertEqual(make_plan(self.root)['kept_releases'], ['v1', 'v2', 'v3', 'v6'])
        def fail_after_removing_manifest(path):
            (path/'release.json').unlink()
            raise OSError('synthetic failure after removing manifest')

        with patch('scripts.storage_cleanup.shutil.rmtree', side_effect=fail_after_removing_manifest):
            with self.assertRaises(OSError):
                rotate_deployed_releases(self.root, runtime, backups)
        self.assertFalse((self.root/'runtime/releases/v0').exists())
        self.assertEqual(
            len([item for item in make_plan(self.root)['candidates'] if item['kind'] == 'retired_release']), 1,
        )
        self.assertEqual(rotate_deployed_releases(self.root, runtime, backups), [])
        for name in ('v4', 'v5'):
            self.assertTrue((self.root/'runtime/releases'/name).is_dir())
        plan = make_plan(self.root)
        self.assertIn('local/work/v0', {r['path'] for r in plan['candidates']})
        apply_plan(self.root, plan)
        self.assertEqual(sorted(p.name for p in (self.root/'runtime/releases').iterdir()), plan['kept_releases'])

    def test_protects_running_versions_and_blocks_cleanup_during_deployment(self):
        runtime = self.root / 'runtime/.runtime'
        runtime.mkdir()
        (runtime/'server.json').write_text(json.dumps({'root': str(self.root/'runtime/releases/v0')}))
        plan = make_plan(self.root)
        self.assertIn('v0', plan['kept_releases'])
        (runtime/'deployment-guard.json').touch()
        with self.assertRaises(DomainError):
            apply_plan(self.root, plan)
        self.assertTrue((self.root/'runtime/releases/v1').exists())

    def test_changed_or_forged_plan_deletes_nothing(self):
        plan = make_plan(self.root)
        (self.cache / 'cache').write_bytes(b'changed')
        with self.assertRaises(DomainError): apply_plan(self.root, plan)
        self.assertTrue((self.root / 'runtime/releases/v0').exists())
        plan = make_plan(self.root); plan['candidates'][0]['path'] = '../outside'
        with self.assertRaises(DomainError): apply_plan(self.root, plan)

    def test_nested_cache_is_covered_by_parent_verification_directory(self):
        nested = self.root / 'local/work/v0/native/module-cache'; nested.mkdir(parents=True)
        (nested / 'cache').write_text('synthetic')
        plan = make_plan(self.root)
        self.assertIn('local/work/v0', [r['path'] for r in plan['candidates']])
        self.assertNotIn('local/work/v0/native/module-cache', [r['path'] for r in plan['candidates']])
        apply_plan(self.root, plan)
        self.assertFalse(nested.exists())

    def test_changed_current_release_and_symlink_are_protected(self):
        plan = make_plan(self.root)
        (self.root / 'runtime/current').unlink(); (self.root / 'runtime/current').symlink_to('releases/v0')
        with self.assertRaises(DomainError): apply_plan(self.root, plan)
        outside = self.root / 'outside'; outside.mkdir(); (outside / 'important').write_text('preserve')
        (self.cache / 'link').symlink_to(outside, target_is_directory=True)
        apply_plan(self.root, make_plan(self.root))
        self.assertEqual((outside / 'important').read_text(), 'preserve')

    def test_only_hash_matched_manual_pairs_are_removed(self):
        directory = self.root / 'runtime/data/backups'; directory.mkdir(parents=True)
        db = b'synthetic snapshot'; body = b'synthetic note'
        database = directory / 'manual-synthetic.sqlite'; database.write_bytes(db)
        with zipfile.ZipFile(database.with_suffix('.notes.zip'), 'w') as z: z.writestr('notes/synthetic.md', body)
        archive = directory / 'protected-synthetic.zip'
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('portfolio.sqlite', db); z.writestr('notes/synthetic.md', body)
            z.writestr('manifest.json', json.dumps({'sha256': hashlib.sha256(db).hexdigest(), 'note_files': {'notes/synthetic.md': hashlib.sha256(body).hexdigest()}}))
        protected = directory / 'protected-before.sqlite'; protected.write_bytes(db)
        plan = make_plan(self.root)
        self.assertEqual(len([r for r in plan['candidates'] if r['kind'] == 'duplicate_manual_backup']), 2)
        apply_plan(self.root, plan)
        self.assertFalse(database.exists()); self.assertTrue(archive.exists()); self.assertTrue(protected.exists())


    def record_verification(self, day, name, *paths):
        work = self.root/'local/work'
        for relative in paths:
            path = work/relative
            (path/'notes').mkdir(parents=True, exist_ok=True)
            (path/'notes/server.log').write_text('starting synthetic-fixture')
            (path/'passed.json').write_text('{"unit":true,"source":true,"notes":true,"browser":true}')
            (path/'source-check.json').write_text('{}')
        record = register_verification(self.root.resolve(), name, f'2040-01-{day:02}T12:00:00+08:00', paths)
        (work/'.verification-rounds.json').write_text(json.dumps(record))

    def test_verification_scope_keeps_five_rounds_and_excludes_protected_or_changed_output(self):
        self.record_verification(1, 'pr-1', 'old/run', 'old/recheck', 'v2/run')
        for day in range(2, 7):
            self.record_verification(day, f'pr-{day}', f'pr-{day}/run')
        self.record_verification(6, 'pr-6', 'pr-6/recheck', 'v0/run')
        work = self.root/'local/work'
        (work/'old/decision.md').write_text('keep this record')
        plan = make_plan(self.root, verification_only=True)
        self.assertEqual(plan['kept_verification_rounds'], ['pr-6','pr-5','pr-4','pr-3','pr-2'])
        self.assertEqual({item['path'] for item in plan['candidates']},
                         {'local/work/old/run','local/work/old/recheck'})
        self.assertNotIn('local/work/v0', {item['path'] for item in make_plan(self.root)['candidates']})

        (work/'old/recheck/screenshot.png').write_bytes(b'changed after review')
        with self.assertRaises(DomainError):
            apply_plan(self.root, plan)
        self.assertTrue((work/'old/run').is_dir())
        result = apply_plan(self.root, make_plan(self.root, verification_only=True))
        self.assertEqual(result['deleted'], ['local/work/old/run'])
        self.assertTrue((work/'old/recheck').is_dir())
        self.assertTrue((work/'old/decision.md').is_file())
        self.assertTrue((self.root/'runtime/releases/v0').is_dir())

    def test_verification_registration_rejects_shared_paths_real_data_and_mixed_material(self):
        self.record_verification(1, 'pr-1', 'checks', 'checkout/run')
        work = self.root/'local/work'
        at = '2040-01-02T12:00:00+08:00'
        with self.assertRaises(DomainError):
            register_verification(self.root.resolve(), 'pr-2', at, ['checks'])
        (work/'checkout/.git').touch()
        with self.assertRaises(DomainError):
            register_verification(self.root.resolve(), 'pr-1', at, ['checkout/run'])
        (work/'checks/notes/portfolio.sqlite').touch()
        with self.assertRaises(DomainError):
            register_verification(self.root.resolve(), 'pr-1', at, ['checks'])
        (work/'checks/notes/portfolio.sqlite').unlink()
        (work/'checks/decision.md').touch()
        with self.assertRaises(DomainError):
            register_verification(self.root.resolve(), 'pr-1', at, ['checks'])


    def test_whole_task_cleanup_requires_preserved_evidence_and_keeps_zip_backups(self):
        work = self.root/'local/work'
        source = work/'finished-task'
        source.mkdir()
        (source/'decision.md').write_text('unique decision')
        (source/'manual.zip').write_bytes(b'original backup fixture')
        (source/'build.log').write_text('successful build')
        (source/'test.log').write_text('Traceback: unique failure')
        for name in ('first.png', 'second.png'):
            (source/name).write_bytes(b'exact duplicate fixture')
        archive = self.root/'materials/archive'
        archive.mkdir(parents=True)
        (archive/'summary.md').write_text('Decision and its evidence')

        result = prepare_task_archive(self.root, 'materials/archive', ['finished-task'])
        plan = json.loads(Path(result['plan']).read_text())
        copies = archive/'evidence/finished-task'
        self.assertTrue(source.is_dir())
        self.assertFalse((copies/'build.log').exists())
        self.assertTrue((copies/'first.png').samefile(copies/'second.png'))
        self.assertTrue((copies/'test.log').is_file())
        (copies/'manual.zip').unlink()
        with self.assertRaises(DomainError):
            apply_plan(self.root, plan)
        self.assertTrue((source/'manual.zip').is_file())
        (copies/'manual.zip').write_bytes((source/'manual.zip').read_bytes())
        with patch('scripts.work_archive.shutil.rmtree', side_effect=OSError('synthetic interrupted cleanup')):
            with self.assertRaises(OSError):
                apply_plan(self.root, plan)
        pending = list(work.glob('.rotation-trash-task-*'))
        self.assertEqual(len(pending), 1)
        self.assertFalse(make_plan(self.root, verification_only=True)['candidates'])
        (copies/'manual.zip').unlink()
        with self.assertRaises(DomainError):
            apply_plan(self.root, plan)
        self.assertTrue(pending[0].is_dir())
        (copies/'manual.zip').write_bytes(b'original backup fixture')
        self.assertEqual(apply_plan(self.root, plan)['archived'], ['finished-task'])
        self.assertFalse(pending[0].exists())
        self.assertEqual(apply_plan(self.root, plan)['already_absent'], ['finished-task'])
        self.assertEqual((copies/'manual.zip').read_bytes(), b'original backup fixture')

    def test_whole_task_archive_protects_recent_batches_linked_worktrees_and_databases(self):
        self.record_verification(1, 'pr-1', 'recent/run')
        work = self.root/'local/work'
        for name in ('checkout', 'local-ledger', 'linked', 'running'):
            (work/name).mkdir()
        (work/'checkout/.git').touch()
        (work/'local-ledger/portfolio.sqlite').touch()
        dev = self.root/'local/dev'
        dev.mkdir()
        (dev/'preview.command').write_text('cd local/work/linked && exec preview\n')
        (dev/'.runtime').mkdir()
        (dev/'.runtime/server.json').write_text(json.dumps({'root': str(work/'running/preview')}))
        archive = self.root/'materials/archive'
        archive.mkdir(parents=True)
        (archive/'summary.md').write_text('Summary')
        for name in ('recent', 'checkout', 'local-ledger', 'linked', 'running'):
            with self.subTest(name=name), self.assertRaises(DomainError):
                prepare_task_archive(self.root, 'materials/archive', [name])
        self.assertFalse((archive/'evidence').exists())


if __name__ == '__main__': unittest.main()
