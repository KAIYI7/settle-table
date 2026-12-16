"""Tests for the encrypted off-host backup. Synthetic data and throwaway passphrases only."""
import contextlib
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from settletable import authority as auth
from tools import health_alert, offsite_backup as ob
from tools.backup_restore import perform_quiescent_backup

PASSPHRASE = 'synthetic test phrase "$%^& 1'
JPEG = b'\xff\xd8\xff\xe0' + b'synthetic_receipt' * 64
SEVEN_ZIP = ob.find_seven_zip()


def archive_name(moment):
    return f'settletable_backup_{moment:%Y%m%d_%H%M%SZ}.7z'


def entries(*moments, verified=True):
    return [{'name': archive_name(m), 'verified': verified} for m in moments]


class RetentionTests(unittest.TestCase):
    NEWEST = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc)

    def test_keeps_recent_days_then_one_per_week(self):
        nights = [self.NEWEST - timedelta(days=n) for n in range(100)]
        expired = ob.select_expired(entries(*nights), 14, 8, archive_name(nights[0]))
        kept = [n for n in nights if archive_name(n) not in expired]
        self.assertEqual(kept[:14], nights[:14])
        weeks = [n.strftime('%G-%V') for n in kept]
        self.assertEqual(len(set(weeks)), 8)
        self.assertEqual(len(kept[14:]), len(set(weeks) - set(weeks[:14])))

    def test_never_expires_the_newest_whatever_the_limits(self):
        nights = [self.NEWEST - timedelta(days=n) for n in range(5)]
        for daily, weekly in ((1, 0), (1, 1), (3, 0)):
            expired = ob.select_expired(entries(*nights), daily, weekly, archive_name(nights[0]))
            self.assertNotIn(archive_name(nights[0]), expired)
            self.assertTrue(expired)

    def test_archives_dated_in_the_future_take_no_slots_and_stay(self):
        nights = [self.NEWEST - timedelta(days=n) for n in range(5)]
        future = [datetime(2099, 1, day, tzinfo=timezone.utc) for day in (1, 2, 3)]
        expired = ob.select_expired(entries(*future, *nights), 2, 0, archive_name(nights[0]))
        self.assertEqual(expired, [archive_name(n) for n in nights[2:]])

    def test_unverified_archives_are_neither_counted_nor_expired(self):
        dates = [self.NEWEST - timedelta(days=n) for n in range(4)]
        listed = entries(dates[0], dates[3]) + entries(dates[1], dates[2], verified=False)
        self.assertEqual(ob.select_expired(listed, 1, 0, archive_name(dates[0])), [archive_name(dates[3])])

    def test_a_long_outage_expires_nothing(self):
        old = [self.NEWEST - timedelta(days=300 + n) for n in range(10)]
        self.assertEqual(ob.select_expired(entries(self.NEWEST, *old), 14, 8, archive_name(self.NEWEST)), [])

    def test_config_refuses_to_keep_nothing(self):
        with self.assertRaises(ob.BackupError):
            ob.Config(dest='x', keep_daily=0)


class PassphraseTests(unittest.TestCase):
    def test_rejects_weak_or_ambiguous_passphrases(self):
        for bad in ('short', 'non-ascii-passphrasé', ' leading space here', 'trailing space here ', 'tab\tin the middle'):
            with self.subTest(bad), self.assertRaises(ob.BackupError):
                ob.check_passphrase(bad)
        self.assertEqual(ob.check_passphrase(PASSPHRASE), PASSPHRASE)

    @unittest.skipUnless(os.name == 'nt', 'DPAPI is a Windows feature')
    def test_stored_passphrase_round_trips_and_is_not_plaintext(self):
        with tempfile.TemporaryDirectory() as folder:
            state_dir = Path(folder)
            ob.store_passphrase(state_dir, PASSPHRASE)
            self.assertNotIn(PASSPHRASE.encode(), (state_dir / 'passphrase.dpapi').read_bytes())
            self.assertEqual(ob.load_passphrase(state_dir), PASSPHRASE)
            (state_dir / 'passphrase.dpapi').write_bytes(b'damaged')
            with self.assertRaises(ob.BackupError):
                ob.load_passphrase(state_dir)

    def test_setup_refuses_a_piped_passphrase(self):
        with patch('sys.stdin', io.StringIO(PASSPHRASE)), self.assertRaises(ob.BackupError):
            ob.prompt_passphrase('Passphrase: ')


class DockerSnapshotTests(unittest.TestCase):
    def run_with(self, results):
        calls = []

        def fake(cmd, **_):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, results.get(cmd[1], 0), '', f'{cmd[1]} said no')
        with patch.object(ob, 'run_tool', fake):
            try:
                ob.docker_snapshot(ob.Config(dest='x', ready_timeout=0), Path('snap'))
                return calls, None
            except ob.BackupError as error:
                return calls, str(error)

    def test_never_stops_the_app_or_passes_it_secrets_or_network(self):
        calls, error = self.run_with({})
        self.assertIsNone(error)
        flat = [' '.join(call) for call in calls]
        self.assertFalse([c for c in flat if 'compose' in c or ' stop ' in c or 'settletable_app' in c])
        run = flat[-1]
        self.assertIn('--network none', run)
        self.assertIn('--pull never', run)
        self.assertIn('--out-dir /tmp/snapshot --copy-to /backups', run)
        self.assertNotIn('--env', run)

    def test_keeps_waiting_while_docker_hangs(self):
        answers = [ob.BackupError('did not finish'), subprocess.CompletedProcess([], 0, '', '')]

        def fake(cmd, **_):
            if cmd[1] != 'version':
                return subprocess.CompletedProcess(cmd, 0, '', '')
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with patch.object(ob, 'run_tool', fake), patch.object(ob.time, 'sleep'):
            ob.docker_snapshot(ob.Config(dest='x', ready_timeout=60), Path('snap'))
        self.assertEqual(answers, [])

    def test_fails_when_docker_volume_or_snapshot_fails(self):
        self.assertIn('Docker is not running', self.run_with({'version': 1})[1])
        calls, error = self.run_with({'volume': 1})
        self.assertIn('does not exist', error)
        self.assertNotIn('run', [call[1] for call in calls])
        self.assertIn('run said no', self.run_with({'run': 1})[1])


class BackupCase(unittest.TestCase):
    """The whole path with real 7-Zip; only the Docker step is replaced by a direct call."""

    def setUp(self):
        if not SEVEN_ZIP:
            if os.environ.get('CI'):
                self.fail('7-Zip is required in CI')
            self.skipTest('7-Zip is not installed')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.state_dir, self.dest = self.base / 'state', self.base / 'offsite'
        self.state_dir.mkdir()
        self.dest.mkdir()
        self.authority = auth.Authority(self.base / 'live.sqlite', storage_dir=self.base / 'live_photos')
        self.addCleanup(self.authority.close)
        self.credential = self.authority.bootstrap('synthetic-meal', (
            auth.Participant('O', 'Organizer', True), auth.Participant('D', 'Diner'),
        )).sessions[0].credential
        self.authority.store_receipt_photo(self.credential, 'synthetic-meal', JPEG, 'image/jpeg', 800, 600)
        self.config = ob.Config(dest=str(self.dest), seven_zip=SEVEN_ZIP, ready_timeout=0, upload_timeout=0)
        ob.log.addHandler(logging.NullHandler())
        ob.log.propagate = False
        self.addCleanup(setattr, ob.log, 'propagate', True)
        self.clock = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)

    def snapshot(self, _config, folder):
        """Like the container: the real tool, but dated by a fake clock so runs never collide."""
        self.clock += timedelta(days=1)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.clock
        with patch('tools.backup_restore.datetime', Clock):
            perform_quiescent_backup(self.base / 'live.sqlite', self.base / 'live_photos', folder)

    def backup(self, **kwargs):
        return ob.run_backup(self.config, self.state_dir, passphrase=PASSPHRASE,
                             **{'snapshot': self.snapshot, **kwargs})

    def problems(self, now=None):
        return ob.health_problems(self.config, self.state(), self.state_dir, now)

    def state(self):
        return json.loads((self.state_dir / 'state.json').read_text())

    def archives(self):
        return sorted(p.name for p in self.dest.iterdir())

    def assert_fails(self, text, **kwargs):
        with self.assertRaises(Exception) as caught:
            self.backup(**kwargs)
        self.assertIn(text, str(caught.exception))
        last = self.state()['last_run']
        self.assertFalse(last['ok'])
        self.assertIn(text, last['error'])
        self.assertFalse((self.state_dir / 'work').exists(), 'plaintext left behind')


class OffsiteBackupTests(BackupCase):
    def test_restore_drill_gives_back_a_working_database_and_photo(self):
        entry = self.backup()
        self.assertEqual(self.archives(), [entry['name']])
        self.assertFalse((self.state_dir / 'work').exists())
        data = (self.dest / entry['name']).read_bytes()
        for secret in (b'SQLite format', b'synthetic_receipt', b'manifest_', b'receipt_photos'):
            self.assertNotIn(secret, data)

        # As on a new laptop: only the archive, the passphrase, 7-Zip and the repository.
        out = self.base / 'new-laptop'
        ob.decrypt(SEVEN_ZIP, self.dest / entry['name'], out, PASSPHRASE)
        result = subprocess.run([
            sys.executable, 'tools/backup_restore.py', 'restore', '--manifest', str(out),
            '--dest-db', str(out / 'live' / 'settletable.sqlite'), '--confirm-stopped',
            '--skip-health-check', '--skip-docker-check'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        restored = auth.Authority(out / 'live' / 'settletable.sqlite')
        try:
            self.assertEqual(len(restored.snapshot(self.credential, 'synthetic-meal').participants), 2)
            photo, meta = restored.get_receipt_photo(self.credential, 'synthetic-meal')
            self.assertEqual(photo, JPEG)
            self.assertEqual(meta['sha256'], hashlib.sha256(JPEG).hexdigest())
            restored.store_receipt_photo(self.credential, 'synthetic-meal', JPEG + b'2', 'image/jpeg', 800, 600)
        finally:
            restored.close()

    def test_restore_test_command_checks_the_newest_archive_and_cleans_up(self):
        self.backup()
        newest = self.backup()
        summary = ob.restore_test(self.config, self.state_dir, passphrase=PASSPHRASE)
        self.assertEqual((summary['archive'], summary['meals'], summary['photos']), (newest['name'], 1, 1))
        self.assertEqual(self.state()['last_restore_test']['archive'], newest['name'])
        self.assertFalse((self.state_dir / 'restore-test').exists())
        with self.assertRaisesRegex(ob.BackupError, 'wrong passphrase'):
            ob.restore_test(self.config, self.state_dir, passphrase='not the right one')
        with open(self.dest / newest['name'], 'r+b') as handle:
            handle.seek(100)
            handle.write(b'damage')
        with self.assertRaisesRegex(ob.BackupError, 'no longer matches'):
            ob.restore_test(self.config, self.state_dir, passphrase=PASSPHRASE)
        self.assertFalse((self.state_dir / 'restore-test').exists())

    def test_retention_deletes_only_its_own_old_archives(self):
        manual = self.dest / 'settletable_backup_20261108_123746Z.7z'  # the first real-meal backup
        manual.write_bytes(b'made by hand')
        self.config.keep_daily, self.config.keep_weekly = 2, 0
        made = [self.backup()['name'] for _ in range(4)]
        self.assertEqual(self.archives(), [manual.name, *made[2:]])
        self.assertEqual([e['name'] for e in self.state()['archives']], made[2:])

    def test_a_failed_run_deletes_nothing(self):
        self.config.keep_daily, self.config.keep_weekly = 1, 0
        good = self.backup()['name']

        def corrupted(_config, folder):
            self.snapshot(_config, folder)
            next(folder.glob('*.sqlite')).write_bytes(b'damaged')
        self.assert_fails('checksum mismatch', snapshot=corrupted)
        self.assertEqual(self.archives(), [good])
        self.assertEqual(self.state()['last_success']['archive'], good)

    def test_rejects_an_incomplete_snapshot(self):
        self.assert_fails('expected one snapshot manifest', snapshot=lambda _config, _folder: None)

        def photo_missing(_config, folder):
            self.snapshot(_config, folder)
            next(folder.glob('receipt_photos_*/*')).unlink()
        self.assert_fails('missing or unexpected files', snapshot=photo_missing)
        self.assertEqual(self.archives(), [])

    def test_a_damaged_copy_is_removed_and_reported(self):
        real = ob.compute_sha256
        with patch.object(ob, 'compute_sha256',
                          lambda path: 'bad' if str(path).endswith('.partial') else real(path)):
            self.assert_fails('does not match the archive')
        self.assertEqual(self.archives(), [])

    def test_an_archive_that_leaks_contents_or_file_names_is_never_copied(self):
        real = ob.run_tool
        for forgotten in (('-p', '-mhe=on'), ('-mhe=on',)):
            def forgets(cmd, **kwargs):
                return real([part for part in cmd if part not in forgotten], **kwargs)
            with self.subTest(forgotten), patch.object(ob, 'run_tool', forgets):
                self.assert_fails('opens without the passphrase')
        self.assertEqual(self.archives(), [])

    def test_an_archive_missing_a_file_is_never_copied(self):
        real = ob.encrypt

        def photo_vanishes(seven_zip, folder, *args):
            next(folder.glob('receipt_photos_*/*')).unlink()
            return real(seven_zip, folder, *args)
        with patch.object(ob, 'encrypt', photo_vanishes):
            self.assert_fails('missing or unexpected files')
        self.assertEqual(self.archives(), [])

    def test_never_overwrites_an_archive_in_the_folder(self):
        name = self.backup()['name']
        self.clock -= timedelta(days=1)
        before = (self.dest / name).read_bytes()
        self.assert_fails('refusing to overwrite')
        self.assertEqual((self.dest / name).read_bytes(), before)

    def test_plaintext_that_cannot_be_removed_fails_the_run_and_status(self):
        real = shutil.rmtree
        self.config.keep_daily, self.config.keep_weekly = 1, 0
        self.backup()
        with patch.object(ob.shutil, 'rmtree', side_effect=OSError('in use')), patch.object(ob.time, 'sleep'):
            with self.assertRaisesRegex(ob.BackupError, 'UNENCRYPTED'):
                self.backup()
        state = self.state()
        self.assertFalse(state['last_run']['ok'])
        # The archive itself is good, so it is recorded as the last success, not the one it replaced.
        self.assertEqual([state['last_success']['archive']], self.archives())
        self.assertTrue(state['archives'][0]['verified'])
        problems = ' '.join(self.problems())
        self.assertIn('UNENCRYPTED working files are left', problems)
        self.assertNotIn('missing', problems)
        self.assertIs(shutil.rmtree, real)
        self.backup()
        self.assertEqual(self.problems(), [])

    @unittest.skipUnless(os.name == 'nt', 'Google Drive ids are NTFS-style streams')
    def test_drive_upload_needs_a_cloud_id(self):
        path = self.dest / 'archive.7z'
        path.write_bytes(b'x')
        self.assertFalse(ob.drive_uploaded(path))
        for value, uploaded in (('local-123', False), ('', False), ('1AbCsyntheticid', True)):
            Path(f'{path}:user.drive.id').write_text(value)
            self.assertEqual(ob.drive_uploaded(path), uploaded, value)

    def test_the_passphrase_never_reaches_a_command_line_or_the_log(self):
        real, commands, stream = ob.run_tool, [], io.StringIO()
        handler = logging.StreamHandler(stream)
        ob.log.addHandler(handler)
        self.addCleanup(ob.log.removeHandler, handler)

        def spy(cmd, **kwargs):
            commands.append(' '.join(map(str, cmd)))
            return real(cmd, **kwargs)
        with patch.object(ob, 'run_tool', spy):
            self.backup()
        self.assertTrue(commands)
        self.assertNotIn(PASSPHRASE, '\n'.join(commands) + stream.getvalue())
        self.assertNotIn(PASSPHRASE, (self.state_dir / 'state.json').read_text())

    def test_a_missing_destination_fails_and_is_not_created(self):
        shutil.rmtree(self.dest)
        self.assert_fails('off-host folder is not available')
        self.assertFalse(self.dest.exists())

    def test_an_unfinished_drive_upload_fails_and_is_not_pruned_until_confirmed(self):
        self.config.confirm_drive_upload = True
        self.config.keep_daily, self.config.keep_weekly = 1, 0
        with patch.object(ob, 'drive_uploaded', return_value=True):
            first = self.backup()['name']
        self.assert_fails('has not uploaded it')       # the real check: no Drive id here
        pending = self.state()['archives'][-1]
        self.assertFalse(pending['verified'])
        self.assertEqual(self.archives(), [first, pending['name']])
        with patch.object(ob, 'drive_uploaded', return_value=True):
            last = self.backup()['name']
        self.assertEqual(self.archives(), [last])

    def test_two_runs_cannot_overlap(self):
        with ob.exclusive(self.state_dir), patch.object(ob.time, 'sleep'), \
                self.assertRaisesRegex(ob.BackupError, 'already running'):
            self.backup()
        self.backup()

    def test_a_killed_run_is_reported_and_its_plaintext_goes_even_if_drive_is_away(self):
        self.backup()
        state = self.state()
        state['last_run'] = {'started': 'then', 'ok': None}
        (self.state_dir / 'state.json').write_text(json.dumps(state))
        for folder in ('work', 'restore-test'):
            (self.state_dir / folder).mkdir()
            (self.state_dir / folder / 'plaintext.sqlite').write_bytes(b'x')
        with ob.exclusive(self.state_dir):
            self.assertEqual(self.problems(), [])  # still running, so nothing is wrong yet
        self.assertIn('cut off before it finished', self.problems()[0])
        self.assertEqual(len(self.problems()), 3)

        self.dest.rename(self.base / 'away')
        self.assert_fails('off-host folder is not available')
        self.assertEqual(ob.plaintext_folders(self.state_dir), [])
        (self.base / 'away').rename(self.dest)
        (self.dest / 'settletable_backup_20261201_000000Z.7z.partial').write_bytes(b'x')
        self.backup()
        self.assertFalse(list(self.dest.glob('*.partial')))
        self.assertEqual(self.problems(), [])

    def test_a_damaged_record_does_not_stop_backups_or_allow_deletion(self):
        self.config.keep_daily, self.config.keep_weekly = 1, 0
        first = self.backup()['name']
        for bad in ('{"archives": [', '[]', '{"archives": [{"name": "../../evil"}]}'):
            (self.state_dir / 'state.json').write_text(bad)
            self.backup()
        self.assertIn(first, self.archives())
        self.assertTrue(list(self.state_dir.glob('state.corrupt-*')))

    @unittest.skipUnless(os.name == 'nt', 'the stored passphrase needs Windows')
    def test_setup_run_status_and_restore_test_from_the_command_line(self):
        def command(*args):
            before = list(ob.log.handlers)
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    return ob.main(['--state-dir', str(self.state_dir), *args])
            finally:
                for handler in set(ob.log.handlers) - set(before):
                    ob.log.removeHandler(handler)
                    handler.close()
        setup = ['setup', '--dest', str(self.dest), '--confirm-drive-upload', '--keep-weekly', '30']
        with patch.object(ob, 'drive_uploaded', return_value=True), patch('sys.stdin.isatty', return_value=True), \
                patch.dict(ob.run_backup.__kwdefaults__, snapshot=self.snapshot), \
                patch('getpass.getpass') as typed:
            self.assertEqual(command('setup', '--dest', str(self.dest)), 1)  # upload check not decided
            typed.assert_not_called()
            typed.side_effect = [PASSPHRASE, 'a different phrase']
            self.assertEqual(command(*setup), 1)
            self.assertFalse((self.state_dir / 'config.json').exists())
            typed.side_effect = [PASSPHRASE, PASSPHRASE]
            self.assertEqual(command(*setup), 0)
            typed.side_effect = [PASSPHRASE, PASSPHRASE]
            with ob.exclusive(self.state_dir), patch.object(ob.time, 'sleep'):
                self.assertEqual(command(*setup), 1)  # a backup is running
            # Enter keeps the stored passphrase. A prompt left open does not block the nightly run.
            typed.side_effect = lambda _: self.assertFalse(ob.is_running(self.state_dir)) or ''
            self.assertEqual(command('setup', '--keep-daily', '3'), 0)
            self.assertEqual(command('setup', '--report-repo', 'me/repo'), 0)
            self.assertEqual(ob.load_config(self.state_dir).report_repo, 'me/repo')
            self.assertEqual(command('setup', '--report-repo', ''), 0)
            self.assertEqual(command('status'), 1)
            self.assertEqual(command('run'), 0)
            self.assertEqual(command('status'), 0)
            typed.side_effect = [PASSPHRASE]
            self.assertEqual(command('restore-test', '--ask-passphrase'), 0)
            self.assertEqual(command('setup', '--no-confirm-drive-upload'), 1)  # same disk as the data
        config = ob.load_config(self.state_dir)
        self.assertEqual((config.keep_daily, config.keep_weekly, config.confirm_drive_upload), (3, 30, True))
        self.assertIn('INFO backup ok', (self.state_dir / 'backup.log').read_text())

    def test_status_reports_health(self):
        self.assertEqual(ob.health_problems(self.config, ob.load_state(self.state_dir), self.state_dir),
                         ['no backup has succeeded yet'])
        entry = self.backup()
        self.assertEqual(self.problems(), [])
        now = datetime.now(timezone.utc)
        self.assertIn('40 hours old', self.problems(now + timedelta(hours=40))[0])
        self.assertIn('dated in the future', self.problems(now - timedelta(days=300))[0])
        (self.dest / entry['name']).unlink()
        self.assertIn('missing or changed', self.problems()[0])


class ReportTests(BackupCase):
    """What a run tells GitHub, which is public."""

    def setUp(self):
        super().setUp()
        self.config.report_repo = 'me/repo'
        self.sent, self.answer = [], subprocess.CompletedProcess([], 0, '', '')
        real = ob.run_tool

        def run_tool(cmd, **kwargs):
            if 'variable' not in cmd:
                return real(cmd, **kwargs)
            self.sent.append((cmd, self.state()['last_run']['ok']))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        patcher = patch.object(ob, 'run_tool', run_tool)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_success_and_failure_are_reported_after_they_are_recorded(self):
        self.backup()
        self.assert_fails('not available', snapshot=self.fail_snapshot)
        (good, good_state), (bad, bad_state) = self.sent
        self.assertEqual((good_state, bad_state), (True, False))
        self.assertEqual(good[1:-1], ['variable', 'set', 'SETTLETABLE_BACKUP_REPORT', '--repo', 'me/repo', '--body'])
        now = datetime.now(timezone.utc)
        self.assertIsNone(health_alert.backup_problem(good[-1], now))  # the two tools agree on the format
        self.assertIn('failed', health_alert.backup_problem(bad[-1], now))
        self.assertRegex(bad[-1], r'^failed \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$')  # no error text

    def fail_snapshot(self, _config, _folder):
        raise ob.BackupError('C:/private/path is not available')

    def test_an_interrupted_run_and_a_full_disk_are_still_reported_as_failed(self):
        def interrupted(_config, _folder):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.backup(snapshot=interrupted)
        self.assertFalse(self.state()['last_run']['ok'])
        real, writes = ob.write_json, []

        def disk_full(path, value):
            writes.append(path)
            if len(writes) > 1:
                raise OSError('no space left')
            real(path, value)
        with patch.object(ob, 'write_json', disk_full), self.assertRaises(OSError):
            self.backup(snapshot=self.fail_snapshot)
        self.assertEqual([cmd[-1].split()[0] for cmd, _ in self.sent], ['failed', 'failed'])

    def test_a_report_that_does_not_get_through_never_fails_a_backup(self):
        for answer in (subprocess.CompletedProcess([], 1, '', 'HTTP 401'), ob.BackupError('no gh'), OSError('x')):
            self.answer = answer
            with self.assertLogs(ob.log, 'WARNING') as logged:
                self.backup()
            self.assertIn('could not be reported', logged.output[-1])
            self.assertTrue(self.state()['last_run']['ok'])

    def test_a_second_run_that_finds_one_running_reports_nothing(self):
        with ob.exclusive(self.state_dir), patch.object(ob.time, 'sleep'), self.assertRaises(ob.BackupError):
            self.backup()
        self.assertEqual(self.sent, [])

    def test_reporting_is_off_until_it_is_set(self):
        self.config.report_repo = ob.Config(dest='x').report_repo
        self.backup()
        self.assertEqual(self.sent, [])
        for bad in ('repo', 'a/b/c', '--help', 'a/b c'):
            with self.assertRaises(ob.BackupError):
                ob.Config(dest='x', report_repo=bad)


class CommandLineTests(unittest.TestCase):
    def test_failure_exits_non_zero_with_a_log_line(self):
        with tempfile.TemporaryDirectory() as folder:
            for command in ('run', 'status', 'restore-test'):
                result = subprocess.run([sys.executable, 'tools/offsite_backup.py', '--state-dir', folder, command],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f'ERROR {command} FAILED: not set up yet', (Path(folder) / 'backup.log').read_text())


@unittest.skipUnless(os.name == 'nt' and shutil.which('pwsh'), 'needs Windows PowerShell 7')
class ScheduledTaskScriptTests(unittest.TestCase):
    """-WhatIf only: nothing is ever registered."""

    def run_script(self, script, state_dir):
        return subprocess.run(['pwsh', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script),
                               '-StateDir', str(state_dir), '-At', '04:30', '-WhatIf'],
                              capture_output=True, text=True)

    def test_previews_only_after_setup_and_outside_a_worktree(self):
        with tempfile.TemporaryDirectory() as folder:
            tools = Path(folder) / 'tools'
            tools.mkdir()
            script = Path(shutil.copy('tools/Register-OffsiteBackupTask.ps1', tools))
            result = self.run_script(script, folder)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Setup has not been completed', result.stderr)
            (Path(folder) / 'config.json').write_text('{}')
            (Path(folder) / 'passphrase.dpapi').write_bytes(b'')
            result = self.run_script(script, folder + '\\')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('04:30', result.stdout)
            self.assertNotIn('\\" run', result.stdout)
            self.assertNotIn('Registered', result.stdout)

            worktree = Path(folder) / '.claude' / 'worktrees' / 'x'
            worktree.mkdir(parents=True)
            script = Path(shutil.copy('tools/Register-OffsiteBackupTask.ps1', worktree))
            self.assertIn('temporary worktree', self.run_script(script, folder).stderr)


if __name__ == '__main__':
    unittest.main()
