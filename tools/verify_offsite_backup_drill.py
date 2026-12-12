"""Docker drill for the encrypted off-host backup. Synthetic data in throwaway volumes only.

Proves, with the real image and the real tools/offsite_backup.py:
1. a backup taken while the app is being written to is consistent and refuses no write;
2. the encrypted archive restores, by the runbook's commands, to an app that serves the data.

Run: py -3.14 tools/verify_offsite_backup_drill.py   (needs Docker and 7-Zip; never uses settletable_data)
"""
import hashlib
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import offsite_backup  # noqa: E402

IMAGE = 'settletable:latest'
MEALS = 10

SEED = f'''
import json, os
from pathlib import Path
from settletable.authority import Authority, Participant
authority = Authority('/data/settletable.sqlite', storage_dir='/data/receipt_photos')
credentials = {{}}
for number in range({MEALS}):
    meal = f'drill-{{number}}'
    credentials[meal] = authority.bootstrap(
        meal, (Participant('O', 'Organizer', True), Participant('D', 'Diner'))).sessions[0].credential
    photo = b'\\xff\\xd8\\xff\\xe0' + os.urandom(1_000_000)
    authority.store_receipt_photo(credentials[meal], meal, photo, 'image/jpeg', 800, 600)
print(json.dumps(credentials))
'''

# Keeps replacing photos (a database write plus file moves and deletes) until told to stop.
WRITER = '''
import itertools, json, os, sys, time
from pathlib import Path
from settletable.authority import Authority, AuthorityError
credentials = json.loads(sys.argv[1])
authority = Authority('/data/settletable.sqlite', storage_dir='/data/receipt_photos')
writes, errors, slowest, stop = 0, {}, 0, time.time() + 300
for meal in itertools.cycle(credentials):
    if Path('/tmp/stop').exists() or time.time() > stop:
        break
    started = time.perf_counter()
    try:
        photo = b'\\xff\\xd8\\xff\\xe0' + os.urandom(1_000_000)
        authority.store_receipt_photo(credentials[meal], meal, photo, 'image/jpeg', 800, 600)
        writes += 1
    except AuthorityError as error:
        errors[error.code] = errors.get(error.code, 0) + 1
    slowest = max(slowest, time.perf_counter() - started)
    Path('/tmp/writes').write_text(str(writes))
    time.sleep(0.01)
print(json.dumps({'writes': writes, 'errors': errors, 'slowest_seconds': round(slowest, 3)}))
'''


def docker(*args):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=300)
    if result.returncode:
        raise RuntimeError(f'docker {args[0]} failed: {result.stderr.strip()}')
    return result.stdout.strip()


def writes_so_far(container):
    result = subprocess.run(['docker', 'exec', container, 'cat', '/tmp/writes'], capture_output=True, text=True)
    return int(result.stdout or 0)


def main():
    drill = f'settletable_drill_{uuid.uuid4().hex[:8]}'
    source, restored, writer, app = (f'{drill}_{name}' for name in ('source', 'restored', 'writer', 'app'))
    passphrase = secrets.token_urlsafe(24)
    try:
        docker('volume', 'create', source)
        docker('volume', 'create', restored)
        credentials = json.loads(docker('run', '--rm', '--network', 'none', '-v', f'{source}:/data', IMAGE,
                                        'python', '-c', SEED))
        print(f'[1/4] seeded {MEALS} synthetic meals with photos')

        with tempfile.TemporaryDirectory(prefix=drill) as folder:
            state_dir, offsite, decrypted = (Path(folder) / name for name in ('state', 'offsite', 'decrypted'))
            state_dir.mkdir()
            offsite.mkdir()
            config = offsite_backup.Config(dest=str(offsite), seven_zip=offsite_backup.find_seven_zip(),
                                           volume=source, image=IMAGE, ready_timeout=0)

            docker('run', '-d', '--name', writer, '--network', 'none', '-v', f'{source}:/data', IMAGE,
                   'python', '-c', WRITER, json.dumps(credentials))
            while not writes_so_far(writer):
                time.sleep(0.2)
            before = writes_so_far(writer)
            entry = offsite_backup.run_backup(config, state_dir, passphrase=passphrase)
            during = writes_so_far(writer) - before
            docker('exec', writer, 'touch', '/tmp/stop')
            docker('wait', writer)
            report = json.loads(docker('logs', writer))
            print(f'[2/4] {entry["name"]} made while the app wrote: {report}, {during} writes during the backup')
            if report['errors'] or not during:
                raise RuntimeError('the backup refused writes, or nothing was written during it')

            # The documented new-host restore (runbook 6.3.1): decrypt with 7-Zip, mark the empty volume
            # with init-db (the app refuses an unmarked volume that holds data), then restore into it.
            offsite_backup.decrypt(config.seven_zip, offsite / entry['name'], decrypted, passphrase)
            docker('run', '--rm', '--network', 'none', '-v', f'{restored}:/data',
                   '-e', f'SETTLETABLE_DATA_VOLUME={restored}', IMAGE,
                   'python', 'tools/bootstrap_meal.py', 'init-db', '--db', '/data/settletable.sqlite')
            docker('run', '--rm', '--network', 'none', '-v', f'{restored}:/data', '-v', f'{decrypted}:/backups', IMAGE,
                   'python', 'tools/backup_restore.py', 'restore', '--manifest', '/backups',
                   '--dest-db', '/data/settletable.sqlite', '--dest-photos', '/data/receipt_photos',
                   '--confirm-stopped', '--skip-health-check', '--skip-docker-check')
            manifest = json.loads(next(decrypted.glob('manifest_*.json')).read_text(encoding='utf-8'))
        print('[3/4] encrypted archive decrypted and restored into an empty volume')

        docker('run', '-d', '--name', app, '-p', '127.0.0.1::8000', '-e', f'SETTLETABLE_DATA_VOLUME={restored}',
               '-v', f'{restored}:/data', IMAGE)
        base = f'http://{docker("port", app, "8000").splitlines()[0]}'
        expected = {meta['meal_id']: meta['sha256'] for meta in manifest['photos'].values()}
        if len(expected) != MEALS:
            raise RuntimeError(f'expected {MEALS} photos in the backup, found {len(expected)}')

        def get(path, credential=None):
            # The app allows only its own host name, whatever port Docker picked.
            headers = {'Host': 'localhost:8000'}
            if credential:
                headers['Authorization'] = f'Bearer {credential}'
            with urllib.request.urlopen(urllib.request.Request(base + path, headers=headers), timeout=10) as reply:
                return reply.read()

        def healthy():
            try:
                return b'healthy' in get('/healthz')
            except OSError:
                return False
        if not offsite_backup.wait_for(healthy, 60, interval=1):
            raise RuntimeError('the restored app did not become healthy')
        for meal, sha in expected.items():
            get(f'/api/meals/{meal}/snapshot', credentials[meal])
            if hashlib.sha256(get(f'/api/meals/{meal}/receipt/photo', credentials[meal])).hexdigest() != sha:
                raise RuntimeError(f'the restored app served the wrong photo for {meal}')
        print(f'[4/4] the restored app serves all {MEALS} meals and their photos')
        print('[DRILL SUCCESS]')
        return 0
    finally:
        subprocess.run(['docker', 'rm', '-f', writer, app], capture_output=True)
        subprocess.run(['docker', 'volume', 'rm', '-f', source, restored], capture_output=True)


if __name__ == '__main__':
    sys.exit(main())
