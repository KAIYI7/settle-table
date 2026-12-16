"""Nightly encrypted off-host backup of the SettleTable database and receipt photos.

Automates the procedure in docs/runbooks/windows_host_operations.md section 6.1.5:

1. tools/backup_restore.py takes the snapshot in a throwaway container while the app runs.
2. 7-Zip encrypts it (AES-256, file names included) before anything leaves this host.
3. The archive is copied to the off-host folder and its SHA-256 is read back and compared.
4. Google Drive's upload is confirmed, when the folder is a Google Drive one.
5. Old archives made by this tool are pruned. The newest verified one never is.

Any failure exits non-zero, writes an ERROR line to backup.log and is shown by `status`.
With --report-repo set, each run also tells GitHub whether it worked, and
.github/workflows/health-alerts.yml alerts the owner about a failed or missing backup.
Only the Python standard library, Docker and 7-Zip are needed.

  setup         choose the folder and store the passphrase (interactive, run by the owner)
  run           take one backup now (what the scheduled task runs)
  status        show the last result; exits non-zero if backups are failing or stale
  restore-test  decrypt and restore an archive into a temporary folder, then delete it
"""
import argparse
import contextlib
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import getpass
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.backup_restore import compute_sha256, perform_verified_restore  # noqa: E402

DEFAULT_STATE_DIR = Path.home() / 'SettleTableBackups' / 'offsite-automation'
CONTAINER_NAME = 'settletable_offsite_backup'
TIMESTAMP = r'\d{8}_\d{6}Z'
ARCHIVE_RE = re.compile(rf'settletable_backup_({TIMESTAMP})\.7z')
MIN_PASSPHRASE = 12
REPORT_VARIABLE = 'SETTLETABLE_BACKUP_REPORT'

log = logging.getLogger('settletable.offsite_backup')


class BackupError(RuntimeError):
    """A step failed; the message is safe to log."""


@dataclass
class Config:
    dest: str
    confirm_drive_upload: bool = False
    seven_zip: str = ''
    volume: str = 'settletable_data'
    image: str = 'settletable:latest'
    keep_daily: int = 14
    keep_weekly: int = 8
    max_age_hours: int = 36
    ready_timeout: int = 900     # Docker Desktop and Google Drive start slowly after a wake or login.
    upload_timeout: int = 1800
    report_repo: str = ''        # owner/name of the GitHub repository that raises alerts; '' is off.

    def __post_init__(self):
        if self.keep_daily < 1 or self.keep_weekly < 0:
            raise BackupError('keep_daily must be at least 1 and keep_weekly at least 0')
        if self.report_repo and not re.fullmatch(r'[\w-]+/[\w.-]+', self.report_repo, re.ASCII):
            raise BackupError('report_repo must look like owner/name')


# --- passphrase -------------------------------------------------------------

def check_passphrase(value):
    """Printable ASCII only: 7-Zip then reads the same bytes from a pipe and from a keyboard."""
    if len(value) < MIN_PASSPHRASE:
        raise BackupError(f'the passphrase must have at least {MIN_PASSPHRASE} characters')
    if not (value.isascii() and value.isprintable()) or value != value.strip():
        raise BackupError('the passphrase must be printable ASCII with no space at either end')
    return value


def _dpapi(data, protect):
    """Encrypt or decrypt with the Windows account's own key (DPAPI, current user)."""
    if os.name != 'nt':
        raise BackupError('storing the passphrase needs Windows (DPAPI)')
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buffer = ctypes.create_string_buffer(data, len(data))
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    result = Blob()
    call = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ui_forbidden = 1
    if not call(ctypes.byref(source), None, None, None, None, ui_forbidden, ctypes.byref(result)):
        raise BackupError(
            f'Windows could not {"protect" if protect else "read"} the stored passphrase '
            f'(error {ctypes.get_last_error()}); run setup again as the account that runs the task')
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(result.data)


def store_passphrase(state_dir, value):
    (state_dir / 'passphrase.dpapi').write_bytes(_dpapi(value.encode('ascii'), True))


def load_passphrase(state_dir):
    path = state_dir / 'passphrase.dpapi'
    if not path.is_file():
        raise BackupError('no stored passphrase; run setup first')
    return _dpapi(path.read_bytes(), False).decode('ascii')


# --- state ------------------------------------------------------------------

def _now():
    return datetime.now(timezone.utc)


def write_json(path, value):
    temp = path.with_suffix('.tmp')
    with open(temp, 'w', encoding='utf-8') as handle:
        json.dump(value, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    # Windows refuses the swap while another process, such as `status`, has the file open.
    for attempt in range(10):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.2)


def load_config(state_dir):
    path = state_dir / 'config.json'
    if not path.is_file():
        raise BackupError(f'not set up yet: {path} is missing; run setup first')
    try:
        return Config(**json.loads(path.read_text(encoding='utf-8')))
    except (ValueError, TypeError) as error:
        raise BackupError(f'{path} is damaged ({error}); delete it, then run setup with --dest and '
                          '--confirm-drive-upload or --no-confirm-drive-upload') from None


def load_state(state_dir):
    """The record of archives this tool made. Retention only ever touches those."""
    path = state_dir / 'state.json'
    if path.is_file():
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
            if all(ARCHIVE_RE.fullmatch(entry['name']) for entry in state['archives']):
                return state
        except (ValueError, TypeError, KeyError):
            pass
        aside = path.with_name(f'state.corrupt-{_now():%Y%m%d%H%M%S}.json')
        os.replace(path, aside)
        log.warning('state.json was unreadable and was moved to %s; archives it listed will not be pruned',
                    aside.name)
    return {'archives': [], 'last_run': None, 'last_success': None, 'last_restore_test': None}


@contextlib.contextmanager
def exclusive(state_dir, wait=5):
    """One backup, restore test or setup at a time. The OS drops the lock if the process dies."""
    with open(state_dir / 'lock', 'a+b') as handle:
        def acquired():
            try:
                if os.name == 'nt':
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                return False
        # The short wait is for `status`, which takes the lock for a moment to see if it is free.
        if not wait_for(acquired, wait, interval=0.5):
            raise BackupError('another backup or restore test is already running')
        yield


def plaintext_folders(state_dir):
    """Work folders that exist now. Outside a run there should be none: they hold decrypted data."""
    return [path for path in (state_dir / 'work', state_dir / 'restore-test') if path.exists()]


def clear_plaintext(state_dir):
    for path in plaintext_folders(state_dir):
        # Antivirus may hold a new file open for a moment.
        for attempt in range(5):
            try:
                shutil.rmtree(path)
                break
            except OSError as error:
                if attempt == 4:
                    raise BackupError(f'UNENCRYPTED working files could not be removed from {path}: {error}') from None
                time.sleep(1)


@contextlib.contextmanager
def plaintext_dir(state_dir, name):
    """A work folder for decrypted data, removed after use.

    If it cannot be removed this only logs, so the caller can still record what it made.
    The caller then has to call clear_plaintext, which fails the command.
    """
    path = state_dir / name
    path.mkdir()
    try:
        yield path
    finally:
        try:
            clear_plaintext(state_dir)
        except BackupError as error:
            log.error('%s', error)


# --- steps ------------------------------------------------------------------

def run_tool(cmd, *, timeout, stdin=None, cwd=None):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                              input=stdin if stdin is not None else '', cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise BackupError(f'{Path(cmd[0]).name} did not finish within {timeout} seconds') from None
    except OSError as error:
        raise BackupError(f'could not start {cmd[0]}: {error}') from None


def _tail(result):
    text = (result.stderr.strip() or result.stdout.strip()).splitlines()
    return ' | '.join(line.strip() for line in text[-4:] if line.strip()) or 'no output'


def wait_for(check, timeout, interval=10):
    """Poll `check` until it is true. Returns False on timeout; always checks at least once."""
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)
    return True


def docker_snapshot(config, snapshot_dir):
    """Run the image's own backup tool against the live volume, without stopping the app.

    The tool holds SQLite's write lock while it reads photos and database. Writing the
    snapshot to the container's own disk first, and only then copying it to the Windows
    folder, keeps that lock short. A plain `docker run` (not compose) keeps the app's
    secrets and network out of this container.
    """
    def docker_ready():
        try:
            return run_tool(['docker', 'version', '--format', '{{.Server.Version}}'], timeout=60).returncode == 0
        except BackupError:  # It can hang while Docker Desktop starts.
            return False
    if not wait_for(docker_ready, config.ready_timeout):
        raise BackupError('Docker is not running')
    # `docker run -v` would silently create a missing volume and back up nothing.
    if run_tool(['docker', 'volume', 'inspect', config.volume], timeout=60).returncode != 0:
        raise BackupError(f"Docker volume '{config.volume}' does not exist")
    remove = ['docker', 'rm', '-f', CONTAINER_NAME]
    run_tool(remove, timeout=60)
    try:
        result = run_tool([
            'docker', 'run', '--rm', '--name', CONTAINER_NAME, '--pull', 'never', '--network', 'none',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '-v', f'{config.volume}:/data', '-v', f'{snapshot_dir}:/backups', config.image,
            'python', 'tools/backup_restore.py', 'backup', '--db', '/data/settletable.sqlite',
            '--photos', '/data/receipt_photos', '--out-dir', '/tmp/snapshot', '--copy-to', '/backups',
        ], timeout=1800)
    except BaseException:
        with contextlib.suppress(BackupError):
            run_tool(remove, timeout=60)
        raise
    if result.returncode != 0:
        raise BackupError(f'snapshot failed: {_tail(result)}')


def check_snapshot(folder):
    """Prove the folder holds exactly one complete snapshot. Returns its timestamp and manifest."""
    manifests = list(folder.glob('manifest_*.json'))
    if len(manifests) != 1:
        raise BackupError(f'expected one snapshot manifest, found {len(manifests)}')
    match = re.fullmatch(rf'manifest_({TIMESTAMP})\.json', manifests[0].name)
    if not match:
        raise BackupError(f'unexpected manifest name {manifests[0].name}')
    stamp = match.group(1)
    manifest = json.loads(manifests[0].read_text(encoding='utf-8'))
    database, photos = f'settletable_{stamp}.sqlite', f'receipt_photos_{stamp}'
    if manifest['database']['filename'] != database or manifest['receipt_photos_dir'] != photos:
        raise BackupError('the manifest does not match the snapshot files')
    expected = {database: manifest['database']['sha256']}
    expected.update({f'{photos}/{name}': meta['sha256'] for name, meta in manifest['photos'].items()})
    found = {p.relative_to(folder).as_posix() for p in folder.rglob('*') if p.is_file()}
    if found != set(expected) | {manifests[0].name}:
        raise BackupError('the snapshot has missing or unexpected files')
    for name, sha in expected.items():
        if compute_sha256(folder / name) != sha:
            raise BackupError(f'checksum mismatch in snapshot file {name}')
    return stamp, manifest


def count_meals(database):
    with contextlib.closing(sqlite3.connect(f'{database.resolve().as_uri()}?mode=ro&immutable=1', uri=True)) as db:
        return db.execute('SELECT COUNT(*) FROM meals').fetchone()[0]


def encrypt(seven_zip, folder, names, archive, passphrase):
    """Create the archive and prove that its contents and file names are closed to anyone else.

    The passphrase goes through stdin, so it never appears in a process list or a log.
    """
    result = run_tool([seven_zip, 'a', '-t7z', '-mhe=on', '-p', '-bd', str(archive), *names],
                      timeout=1800, stdin=f'{passphrase}\n{passphrase}\n', cwd=folder)
    if result.returncode != 0 or not archive.is_file():
        raise BackupError(f'7-Zip could not create the archive: {_tail(result)}')
    if run_tool([seven_zip, 'l', str(archive)], timeout=600, stdin=f'{secrets.token_hex(16)}\n').returncode == 0:
        raise BackupError('the new archive opens without the passphrase; it was not copied')


def decrypt(seven_zip, archive, folder, passphrase):
    # No -p here: with a bare -p, 7-Zip 25.01 tries an empty passphrase instead of asking.
    result = run_tool([seven_zip, 'x', '-bd', '-y', f'-o{folder}', str(archive)],
                      timeout=1800, stdin=f'{passphrase}\n')
    if result.returncode != 0:
        raise BackupError(f'could not decrypt {archive.name} (wrong passphrase or damaged file): {_tail(result)}')


def copy_verified(archive, dest_dir):
    """Copy under a temporary name and only give it the real name once its hash matches."""
    final, partial = dest_dir / archive.name, dest_dir / f'{archive.name}.partial'
    if final.exists():
        raise BackupError(f'{final} already exists; refusing to overwrite it')
    sha = compute_sha256(archive)
    try:
        with open(archive, 'rb') as source, open(partial, 'xb') as target:
            shutil.copyfileobj(source, target, 1024 * 1024)
            target.flush()
            os.fsync(target.fileno())
        if compute_sha256(partial) != sha:
            raise BackupError(f'the copy in {dest_dir} does not match the archive')
        os.rename(partial, final)
    except (OSError, BackupError):
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        raise
    return final, sha


def drive_uploaded(path):
    """True once Google Drive for desktop has replaced its temporary `local-` id with a cloud id."""
    try:
        with open(f'{path}:user.drive.id', encoding='utf-8') as handle:
            file_id = handle.read().strip()
    except OSError:
        return False
    return bool(file_id) and not file_id.startswith('local')


def select_expired(archives, keep_daily, keep_weekly, protect):
    """Names to delete: not the newest of one of the latest N days or N weeks that have a backup.

    Counting days that have a backup, not calendar age, means a long outage expires nothing.
    `protect` is the archive just made and verified, so it is the newest. Archives dated after
    it came from a wrong clock. Those, and unverified ones, are neither counted nor deleted.
    """
    verified = sorted((entry['name'] for entry in archives
                       if entry['verified'] and entry['name'] <= protect), reverse=True)
    keep = {protect}
    for limit, period in ((keep_daily, '%Y-%m-%d'), (keep_weekly, '%G-%V')):
        seen = set()
        for name in verified:
            stamp = ARCHIVE_RE.fullmatch(name).group(1)
            bucket = datetime.strptime(stamp, '%Y%m%d_%H%M%SZ').strftime(period)
            if bucket not in seen and len(seen) < limit:
                seen.add(bucket)
                keep.add(name)
    return [name for name in verified if name not in keep]


def prune(config, state, protect):
    for name in select_expired(state['archives'], config.keep_daily, config.keep_weekly, protect):
        try:
            (Path(config.dest) / name).unlink(missing_ok=True)
        except OSError as error:
            log.warning('could not delete old archive %s: %s', name, error)
            continue
        state['archives'] = [entry for entry in state['archives'] if entry['name'] != name]
        log.info('deleted old archive %s', name)


# --- commands ---------------------------------------------------------------

def find_gh():
    program_files = Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'GitHub CLI' / 'gh.exe'
    return str(program_files) if program_files.is_file() else shutil.which('gh') or 'gh'


def report_result(config, ok):
    """Tell GitHub how the run went. The repository is public: send only the result and the time.

    A failure here is only logged. If this does not get through, the workflow alerts once the last report is too old."""
    if not config.report_repo:
        return
    try:
        result = run_tool([find_gh(), 'variable', 'set', REPORT_VARIABLE, '--repo', config.report_repo,
                           '--body', f'{"ok" if ok else "failed"} {_now():%Y-%m-%dT%H:%M:%S+00:00}'], timeout=60)
        if result.returncode != 0:
            raise BackupError(_tail(result))
        log.info('result reported to %s', config.report_repo)
    except Exception as error:
        log.warning('the result could not be reported to %s: %s', config.report_repo, error)


def run_backup(config, state_dir, *, passphrase=None, snapshot=docker_snapshot):
    """Take one backup. Raises on any failure, after recording it in state.json."""
    state_dir = Path(state_dir).resolve()
    with exclusive(state_dir):
        state = load_state(state_dir)
        state['last_run'] = {'started': _now().isoformat(), 'ok': None}
        write_json(state_dir / 'state.json', state)
        try:
            clear_plaintext(state_dir)  # left by a run that was killed
            entry = _backup_steps(config, state_dir, state, passphrase, snapshot)
            # The archive is good even if the cleanup below fails, and older ones may be pruned already.
            state['last_success'] = {'finished': _now().isoformat(), 'archive': entry['name']}
            clear_plaintext(state_dir)
        except BaseException as error:
            state['last_run'].update(finished=_now().isoformat(), ok=False, error=str(error) or type(error).__name__)
            try:
                write_json(state_dir / 'state.json', state)
            finally:  # a full disk must not silence the alert too
                report_result(config, False)
            raise
        state['last_run'].update(finished=_now().isoformat(), ok=True, archive=entry['name'])
        write_json(state_dir / 'state.json', state)
        report_result(config, True)
        return entry


def _backup_steps(config, state_dir, state, passphrase, snapshot):
    dest = Path(config.dest)
    # Never create the folder: if Google Drive is not mounted that would be a local folder.
    if not wait_for(dest.is_dir, config.ready_timeout):
        raise BackupError(f'off-host folder is not available: {dest}')
    passphrase = passphrase or load_passphrase(state_dir)
    for leftover in dest.glob('settletable_backup_*.7z.partial'):
        leftover.unlink()

    with plaintext_dir(state_dir, 'work') as work:
        snapshot_dir = work / 'snapshot'
        snapshot_dir.mkdir()
        snapshot(config, snapshot_dir)
        stamp, manifest = check_snapshot(snapshot_dir)
        meals = count_meals(snapshot_dir / manifest['database']['filename'])
        archive = work / f'settletable_backup_{stamp}.7z'
        names = [f'manifest_{stamp}.json', manifest['database']['filename'], manifest['receipt_photos_dir']]
        encrypt(config.seven_zip, snapshot_dir, names, archive, passphrase)
        # Open it the way a restore would, and check every file against the manifest.
        decrypt(config.seven_zip, archive, work / 'check', passphrase)
        check_snapshot(work / 'check')
        final, sha = copy_verified(archive, dest)

    entry = {'name': final.name, 'sha256': sha, 'size_bytes': final.stat().st_size, 'meals': meals,
             'photos': manifest['photo_count'], 'verified': not config.confirm_drive_upload}
    state['archives'].append(entry)
    write_json(state_dir / 'state.json', state)

    if config.confirm_drive_upload:
        # Archives from runs that ended before their upload finished count once it has.
        for pending in state['archives']:
            if not pending['verified'] and pending is not entry:
                pending['verified'] = drive_uploaded(dest / pending['name'])
        if not wait_for(lambda: drive_uploaded(final), config.upload_timeout, interval=5):
            raise BackupError(f'{final.name} was copied, but Google Drive has not uploaded it; '
                              'check that Drive is signed in, online and has space')
        entry['verified'] = True
    log.info('backup ok: %s, %d bytes, %d meals, %d photos, sha256 %s',
             entry['name'], entry['size_bytes'], meals, entry['photos'], sha)
    prune(config, state, protect=entry['name'])
    return entry


def restore_test(config, state_dir, *, archive=None, passphrase=None):
    """Restore an off-host archive into a temporary folder and check it. Never touches the app's data."""
    state_dir = Path(state_dir).resolve()
    with exclusive(state_dir):
        state = load_state(state_dir)
        known = {entry['name']: entry for entry in state['archives']}
        if archive is None:
            if not state['last_success']:
                raise BackupError('no backup has succeeded yet')
            archive = Path(config.dest) / state['last_success']['archive']
        archive = Path(archive)
        passphrase = passphrase or load_passphrase(state_dir)
        clear_plaintext(state_dir)
        with plaintext_dir(state_dir, 'restore-test') as work:
            try:
                local = Path(shutil.copyfile(archive, work / archive.name))
            except OSError as error:
                raise BackupError(f'could not read {archive}: {error}') from None
            if archive.name in known and compute_sha256(local) != known[archive.name]['sha256']:
                raise BackupError(f'{archive.name} no longer matches the hash recorded when it was made')
            decrypt(config.seven_zip, local, work / 'decrypted', passphrase)
            stamp, _ = check_snapshot(work / 'decrypted')
            database = work / 'restored' / 'settletable.sqlite'
            result = perform_verified_restore(
                work / 'decrypted' / f'manifest_{stamp}.json', database, database.parent / 'receipt_photos',
                confirm_stopped=True, check_url=None, check_docker=False, keep_backup=False)
            summary = {'at': _now().isoformat(), 'archive': archive.name, 'meals': count_meals(database),
                       'photos': result['restored_photos_count']}
        state['last_restore_test'] = summary
        write_json(state_dir / 'state.json', state)
        clear_plaintext(state_dir)
        log.info('restore test ok: %s, %d meals, %d photos', summary['archive'], summary['meals'], summary['photos'])
        return summary


def is_running(state_dir):
    try:
        with exclusive(state_dir, wait=0):
            return False
    except BackupError:
        return True


def health_problems(config, state, state_dir, now=None):
    """Reasons `status` should fail; empty when the newest backup is recent and present."""
    problems = []
    last_run, success = state['last_run'], state['last_success']
    if last_run and last_run['ok'] is False:
        problems.append(f"the last run failed: {last_run['error']}")
    if not is_running(state_dir):
        if last_run and last_run['ok'] is None:
            problems.append(f"the last run, started {last_run['started']}, was cut off before it finished")
        for path in plaintext_folders(state_dir):
            problems.append(f'UNENCRYPTED working files are left in {path}; the next run removes them')
    if not success:
        return [*problems, 'no backup has succeeded yet']
    age = (now or _now()) - datetime.fromisoformat(success['finished'])
    if age > timedelta(hours=config.max_age_hours):
        problems.append(f"the last good backup is {age.total_seconds() / 3600:.0f} hours old "
                        f'(limit {config.max_age_hours})')
    elif age < -timedelta(hours=1):
        problems.append(f"the last good backup is dated in the future ({success['finished']}); "
                        'check the clock, then run a new backup')
    entry = next((e for e in state['archives'] if e['name'] == success['archive']), None)
    path = Path(config.dest) / success['archive']
    if entry is None or not path.is_file() or path.stat().st_size != entry['size_bytes']:
        problems.append(f"the last good archive is missing or changed: {path}")
    return problems


def status_command(args):
    config, state = load_config(args.state_dir), load_state(args.state_dir)
    if is_running(args.state_dir):
        print('A backup, restore test or setup is running now.')
    problems = health_problems(config, state, args.state_dir)
    success, test = state['last_success'], state['last_restore_test']
    print(f"Last good backup:  {success['finished'] + '  ' + success['archive'] if success else 'never'}")
    print(f"Last restore test: {test['at'] + '  ' + test['archive'] if test else 'never'}")
    print(f"Archives kept:     {len(state['archives'])} in {config.dest}")
    print(f"Log:               {args.state_dir / 'backup.log'}")
    for problem in problems:
        print(f'PROBLEM: {problem}')
    print('FAILING' if problems else 'OK')
    return 1 if problems else 0


def find_seven_zip():
    program_files = Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / '7-Zip' / '7z.exe'
    return str(program_files) if program_files.is_file() else shutil.which('7z') or shutil.which('7zz') or ''


def prompt_passphrase(prompt):
    if not sys.stdin.isatty():
        raise BackupError('run this in a terminal window; the passphrase is only accepted from the keyboard')
    return getpass.getpass(prompt)


def setup_command(args):
    """Ask for the passphrase and save the settings. Options left out keep their current value."""
    settings = {'dest': None}
    if (args.state_dir / 'config.json').is_file():
        settings = asdict(load_config(args.state_dir))
    given = ('dest', 'confirm_drive_upload', 'seven_zip', 'volume', 'image', 'keep_daily', 'keep_weekly',
             'report_repo')
    settings.update({name: getattr(args, name) for name in given if getattr(args, name) is not None})
    if not settings['dest'] or 'confirm_drive_upload' not in settings:
        raise BackupError('the first setup needs --dest, and either --confirm-drive-upload (a Google Drive folder) '
                          'or --no-confirm-drive-upload (a USB drive or network share)')
    dest = Path(settings['dest']).resolve()
    if not dest.is_dir():
        raise BackupError(f'{dest} does not exist')
    config = Config(**{**settings, 'dest': str(dest)})
    if not config.confirm_drive_upload and dest.stat().st_dev == args.state_dir.stat().st_dev:
        raise BackupError(f'{dest} is on the same drive as {args.state_dir}, so it is not off-host. Use another '
                          'drive, or --confirm-drive-upload for a folder that Google Drive uploads')
    config.seven_zip = config.seven_zip or find_seven_zip()
    if not config.seven_zip:
        raise BackupError('7-Zip was not found; pass --seven-zip')

    stored = (args.state_dir / 'passphrase.dpapi').is_file()
    print('Choose the passphrase that encrypts the backups. Save it in a password manager first: if this\n'
          'laptop is lost, that saved copy is the only way to open them.')
    passphrase = prompt_passphrase(
        'Passphrase (Enter keeps the stored one): ' if stored else 'Passphrase: ')
    if passphrase or not stored:
        check_passphrase(passphrase)
        if prompt_passphrase('Type it again: ') != passphrase:
            raise BackupError('the two entries do not match')
        if stored:
            print('Older archives still need the passphrase they were made with. Keep both.')
    else:
        passphrase = load_passphrase(args.state_dir)
    # Only now, so a prompt left open cannot block the nightly run.
    with exclusive(args.state_dir):
        clear_plaintext(args.state_dir)
        with plaintext_dir(args.state_dir, 'work') as work:
            (work / 'probe.txt').write_text('probe', encoding='ascii')
            encrypt(config.seven_zip, work, ['probe.txt'], work / 'probe.7z', passphrase)
            decrypt(config.seven_zip, work / 'probe.7z', work / 'check', passphrase)
        store_passphrase(args.state_dir, passphrase)
        write_json(args.state_dir / 'config.json', asdict(config))
    print(f'Saved to {args.state_dir}:')
    for name, value in asdict(config).items():
        print(f'  {name} = {value}')
    print('Next: run, status and restore-test --ask-passphrase.')
    return 0


def run_command(args):
    run_backup(load_config(args.state_dir), args.state_dir)
    return 0


def restore_test_command(args):
    passphrase = prompt_passphrase('Passphrase from your password manager: ') if args.ask_passphrase else None
    restore_test(load_config(args.state_dir), args.state_dir, archive=args.archive, passphrase=passphrase)
    return 0


def configure_logging(state_dir):
    formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s', '%Y-%m-%dT%H:%M:%SZ')
    formatter.converter = time.gmtime
    for handler in (RotatingFileHandler(state_dir / 'backup.log', maxBytes=1_000_000, backupCount=3,
                                        encoding='utf-8'), logging.StreamHandler()):
        handler.setFormatter(formatter)
        log.addHandler(handler)
    log.setLevel(logging.INFO)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--state-dir', type=Path, default=DEFAULT_STATE_DIR,
                        help='settings, stored passphrase, log and working files (default: %(default)s)')
    commands = parser.add_subparsers(dest='command', required=True)
    setup = commands.add_parser('setup', help='choose the folder and store the passphrase')
    setup.add_argument('--dest', help='existing off-host folder for the encrypted archives')
    setup.add_argument('--confirm-drive-upload', action=argparse.BooleanOptionalAction,
                       help='the folder is in Google Drive for desktop: fail unless each upload finishes')
    setup.add_argument('--seven-zip', help='path to 7z.exe (default: found automatically)')
    setup.add_argument('--volume', help=f'default: {Config.volume}')
    setup.add_argument('--image', help=f'default: {Config.image}')
    setup.add_argument('--keep-daily', type=int, help=f'default: {Config.keep_daily}')
    setup.add_argument('--keep-weekly', type=int, help=f'default: {Config.keep_weekly}')
    setup.add_argument('--report-repo', help='owner/name of the GitHub repository that alerts you about a failed '
                       "or missing backup, through this account's gh sign-in ('' turns it off)")
    setup.set_defaults(handler=setup_command)
    commands.add_parser('run', help='take one backup now').set_defaults(handler=run_command)
    commands.add_parser('status', help='show the last result').set_defaults(handler=status_command)
    test = commands.add_parser('restore-test', help='restore an archive into a temporary folder')
    test.add_argument('--archive', type=Path, help='default: the newest verified archive')
    test.add_argument('--ask-passphrase', action='store_true',
                      help='type the passphrase, to prove the copy in your password manager works')
    test.set_defaults(handler=restore_test_command)
    args = parser.parse_args(argv)

    args.state_dir = args.state_dir.resolve()
    args.state_dir.mkdir(parents=True, exist_ok=True)
    configure_logging(args.state_dir)
    try:
        return args.handler(args)
    except KeyboardInterrupt:
        log.error('%s interrupted', args.command)
        return 1
    except Exception as error:
        log.error('%s FAILED: %s', args.command, error, exc_info=not isinstance(error, BackupError))
        return 1


if __name__ == '__main__':
    sys.exit(main())
