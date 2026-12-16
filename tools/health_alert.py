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
BLOCKED_TITLE = 'Alert: SettleTable cannot be checked'
TEST_TITLE = 'Test: SettleTable alerts work'
SITE_HELP = ('Check that the laptop is on, awake and online, and that Docker Desktop is running. '
             f'Then see `{RUNBOOK}`.')
BACKUP_HELP = ('On the laptop, in the main checkout, run `py -3.14 tools\\offsite_backup.py status`. '
               f'It prints the reason. Fixes are in `{RUNBOOK}`, section 6.1.6.')


BLOCKED_HELP = ('The site may be fine, but outages are not noticed while this lasts. Open the site yourself, then look for '
                'blocked requests to `/healthz` in the Cloudflare dashboard, under Security.')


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
        blocked = False
        if attempt:
            sleep(WAIT_SECONDS)
        try:
            status, headers, body = get(url)
        except Exception as error:  # DNS, TLS, timeout, connection reset or a cut-off answer
            problem = f'no answer ({type(error).__name__})'
            continue
        # Cloudflare answered for itself: a challenge, a block or a rate limit. The app sends none of these here.
        if headers.get('cf-mitigated') or status in (403, 429):
            blocked = True
            continue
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
    if blocked:
        raise CannotTell('Cloudflare stopped the checker before it reached the site')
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
        # Close first: if that keeps failing, the owner must not get a new comment every run.
        self._api('PATCH', f'issues/{number}', {'state': 'closed', 'state_reason': 'completed'})
        self._api('POST', f'issues/{number}/comments', {'body': comment})


def sync(issues, title, problem, help_text, now, closing='Working again'):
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
        issues.close(number, f'{closing} at {stamp}.')
    return f'closed {len(numbers)} issue(s)' if numbers else 'nothing to do'


def check(issues, url, report, *, get=fetch, sleep=time.sleep, now=None, out=print):
    """Returns the exit code: 1 when GitHub would not let an alert be read, opened or closed."""
    now = now or datetime.now(timezone.utc)

    def check_site():
        try:
            problem = site_problem(url, get, sleep)
        except CannotTell as error:
            # Leave any outage issue as it is, and say once that nobody is watching.
            return f'{error}; {sync(issues, BLOCKED_TITLE, str(error), BLOCKED_HELP, now)}'
        done = sync(issues, SITE_TITLE, problem, SITE_HELP, now)  # first, so nothing can hold up an outage alert
        sync(issues, BLOCKED_TITLE, None, BLOCKED_HELP, now)
        return f'{problem or "ok"}; {done}'

    def check_backup():
        if not report:
            return f'not reported, so not checked; {sync(issues, BACKUP_TITLE, None, BACKUP_HELP, now, "No longer checked")}'
        problem = backup_problem(report, now)
        return f'{problem or "ok"}; {sync(issues, BACKUP_TITLE, problem, BACKUP_HELP, now)}'

    failed = False
    for name, look in (('site', check_site), ('backup', check_backup)):
        # One check that cannot be done must not hide the other.
        try:
            out(f'{name}: {look()}')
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
