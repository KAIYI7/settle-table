"""Tell the owner when the live site is down or the nightly backup fails.

Run on a schedule by .github/workflows/health-alerts.yml, so it works while the host is off.
A problem opens one GitHub issue assigned to the owner, which GitHub emails them; recovery closes
it. Rules: .scratch/health-alerts/SPEC.md. Everything printed or posted here is public.

  check   look at the site and the last backup report, then open or close issues
  test    open and close a test issue, to prove that the email arrives
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

ATTEMPTS = 4
WAIT_SECONDS = 30
BACKUP_MAX_AGE = timedelta(hours=36)
BOT = 'github-actions[bot]'
RUNBOOK = 'docs/runbooks/windows_host_operations.md'

SITE_TITLE = 'Alert: SettleTable is not answering'
BACKUP_TITLE = 'Alert: the nightly SettleTable backup needs attention'
TEST_TITLE = 'Test: SettleTable alerts work'
SITE_HELP = ('Check that the laptop is on, awake and online, and that Docker Desktop is running. '
             f'Then see `{RUNBOOK}`.')
BACKUP_HELP = ('On the laptop, in the main checkout, run `py -3.14 tools\\offsite_backup.py status`. '
               f'It prints the reason. Fixes are in `{RUNBOOK}`, section 6.1.6.')


class CannotTell(RuntimeError):
    """The check itself did not work, so it says nothing about the site or the backup."""


def fetch(url):
    """(status, headers, first bytes of the body), or an OSError when nothing answered."""
    request = urllib.request.Request(url, headers={'User-Agent': 'health-check', 'Cache-Control': 'no-cache'})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.headers, response.read(4096)
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.headers, b''


def site_problem(url, get=fetch, sleep=time.sleep):
    """None when the site is healthy, else a short public description."""
    problem = None
    for attempt in range(ATTEMPTS):
        if attempt:
            sleep(WAIT_SECONDS)
        try:
            status, headers, body = get(url)
        except Exception as error:  # DNS, TLS, timeout, connection reset or a cut-off answer
            problem = f'no answer ({type(error).__name__})'
            continue
        if headers.get('cf-mitigated'):
            raise CannotTell('Cloudflare challenged the checker instead of passing the request on')
        if status != 200:
            problem = f'HTTP {status}'
            continue
        try:
            healthy = json.loads(body)['ok'] is True
        except (ValueError, KeyError, TypeError):
            healthy = False
        if healthy:
            return None
        problem = 'an unexpected answer'
    return problem


def backup_problem(report, now):
    """None when the last backup report is good and recent, else a short public description."""
    try:
        result, stamp = report.split()
        when = datetime.fromisoformat(stamp)
        age = now - when
        if result not in ('ok', 'failed') or age < -timedelta(hours=1):
            raise ValueError
    except (ValueError, TypeError):
        return 'the last backup report could not be read'
    if result == 'failed':
        return f'the backup that ended at {when:%Y-%m-%d %H:%M} UTC failed'
    if age > BACKUP_MAX_AGE:
        return f'no backup has been reported since {when:%Y-%m-%d %H:%M} UTC'
    return None


class Issues:
    """This repository's alert issues, through the gh command line."""

    def __init__(self, repo, owner, run=subprocess.run):
        self.repo, self.owner, self._run = repo, owner, run

    def _api(self, method, path, fields=None):
        command = ['gh', 'api', '--method', method, f'repos/{self.repo}/{path}']
        if fields is not None:
            command += ['--input', '-']
        result = self._run(command, input=None if fields is None else json.dumps(fields), capture_output=True, text=True,
                           encoding='utf-8', timeout=60)
        if result.returncode:
            raise CannotTell(f'GitHub refused {method} {path.split("?")[0]}: {result.stderr.strip()[:200]}')
        return json.loads(result.stdout)

    def find(self, title):
        # Anyone can open an issue here, so only the workflow's own count.
        listed = self._api('GET', f'issues?state=open&creator={BOT.replace("[", "%5B").replace("]", "%5D")}&per_page=100')
        return [i['number'] for i in listed
                if i['title'] == title and i['user']['login'] == BOT and 'pull_request' not in i]

    def open(self, title, body):
        return self._api('POST', 'issues', {'title': title, 'body': body, 'assignees': [self.owner]})['number']

    def close(self, number, comment):
        self._api('POST', f'issues/{number}/comments', {'body': comment})
        self._api('PATCH', f'issues/{number}', {'state': 'closed', 'state_reason': 'completed'})


def sync(issues, title, problem, help_text, now):
    """Open one issue for a new problem, or close it once the problem is gone."""
    numbers = issues.find(title)
    stamp = f'{now:%Y-%m-%d %H:%M} UTC'
    if problem and not numbers:
        number = issues.open(title, f'Found at {stamp}: {problem}.\n\n{help_text}\n\n'
                                    'This issue closes itself once the problem is gone.')
        return f'opened issue {number}'
    if problem:
        return f'issue {numbers[0]} is already open'
    for number in numbers:
        issues.close(number, f'Working again at {stamp}.')
    return f'closed {len(numbers)} issue(s)' if numbers else 'nothing to do'


def check(issues, url, report, *, get=fetch, sleep=time.sleep, now=None, out=print):
    """Returns the exit code: 1 when a check or an alert could not be done."""
    now = now or datetime.now(timezone.utc)
    checks = [('site', SITE_TITLE, lambda: site_problem(url, get, sleep), SITE_HELP)]
    if report:
        checks.append(('backup', BACKUP_TITLE, lambda: backup_problem(report, now), BACKUP_HELP))
    else:
        out('backup: not reported yet, so not checked')
    failed = False
    for name, title, look, help_text in checks:
        # One check that cannot be done must not hide the other.
        try:
            problem = look()
            out(f'{name}: {problem or "ok"}; {sync(issues, title, problem, help_text, now)}')
        except Exception as error:
            failed = True
            out(f'{name}: could not be checked: {error}')
    return 1 if failed else 0


def send_test(issues, out=print):
    number = issues.open(TEST_TITLE, 'This is only a test. If GitHub emailed you about it, alerts reach you.')
    issues.close(number, 'Test finished. Nothing is wrong.')
    out(f'opened and closed test issue {number}')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('check', 'test'))
    args = parser.parse_args(argv)
    issues = Issues(os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_REPOSITORY_OWNER'])
    if args.command == 'test':
        return send_test(issues)
    return check(issues, os.environ['HEALTH_URL'], os.environ.get('BACKUP_REPORT', '').strip())


if __name__ == '__main__':
    sys.exit(main())
