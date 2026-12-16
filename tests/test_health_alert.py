"""Tests for the site and backup alerts (.scratch/health-alerts/SPEC.md). Nothing leaves this machine."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import subprocess
import threading
import unittest

from tools import health_alert as ha

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
GOOD = (200, {}, b'{"ok":true,"status":"healthy"}')
FRESH = 'ok 2026-12-15T20:00:13+00:00'
BOT = {'login': ha.BOT}


class FakeGitHub:
    """Stands in for `gh api`, keeping issues the way GitHub would."""

    def __init__(self, *existing):
        self.issues = [dict(number=n, title=title, user={'login': who}, state='open')
                       for n, (title, who) in enumerate(existing, 1)]
        self.comments, self.refuse = [], False

    def __call__(self, command, input=None, **_):
        if self.refuse:
            return subprocess.CompletedProcess(command, 1, '', 'HTTP 503')
        method, path = command[3], command[4].removeprefix('repos/me/repo/')
        fields = json.loads(input) if input else {}
        if method == 'GET':
            result = [i for i in self.issues if i['state'] == 'open']
        elif path == 'issues':
            result = dict(fields, number=len(self.issues) + 1, user=BOT, state='open')
            self.issues.append(result)
        elif path.endswith('/comments'):
            result = fields
            self.comments.append((int(path.split('/')[1]), fields['body']))
        else:
            result = next(i for i in self.issues if i['number'] == int(path.split('/')[1]))
            result.update(fields)
        return subprocess.CompletedProcess(command, 0, json.dumps(result), '')

    def open_titles(self):
        return [i['title'] for i in self.issues if i['state'] == 'open']


class SiteTests(unittest.TestCase):
    def look(self, *answers):
        self.waits, answers = [], list(answers)

        def get(_url):
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return ha.site_problem('https://site.test/healthz', get, self.waits.append)

    def test_a_healthy_site_is_asked_once(self):
        self.assertIsNone(self.look(GOOD))
        self.assertEqual(self.waits, [])

    def test_a_deploy_or_blip_is_not_a_problem(self):
        self.assertIsNone(self.look(OSError('reset'), (502, {}, b''), GOOD))

    def test_every_kind_of_outage_is_a_problem(self):
        for answer, text in ((TimeoutError('slow'), 'no answer (TimeoutError)'), ((530, {}, b''), 'HTTP 530'),
                             ((200, {}, b'<html>'), 'unexpected'), ((200, {}, b'{"ok":false}'), 'unexpected'),
                             ((200, {}, b'[]'), 'unexpected'), ((200, {}, b''), 'unexpected')):
            with self.subTest(text):
                self.assertIn(text, self.look(answer))
                self.assertEqual(sum(self.waits), 90)

    def test_a_cloudflare_challenge_says_nothing_about_the_site(self):
        with self.assertRaises(ha.CannotTell):
            self.look((403, {'cf-mitigated': 'challenge'}, b''))

    def test_fetch_reads_real_answers_and_real_silence(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == '/good' else 503)
                self.end_headers()
                self.wfile.write(GOOD[2])

            def log_message(self, *_):
                pass
        server = HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}'
        try:
            self.assertIsNone(ha.site_problem(f'{url}/good'))
            self.assertEqual(ha.site_problem(f'{url}/bad', sleep=lambda _: None), 'HTTP 503')
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn('no answer', ha.site_problem(f'{url}/good', sleep=lambda _: None))


class BackupTests(unittest.TestCase):
    def test_recent_success_is_fine(self):
        self.assertIsNone(ha.backup_problem(FRESH, NOW))
        self.assertIsNone(ha.backup_problem(f'ok {(NOW - ha.BACKUP_MAX_AGE).isoformat()}', NOW))

    def test_a_failed_or_missing_backup_is_a_problem(self):
        self.assertIn('failed', ha.backup_problem('failed 2026-12-16T11:59:00+00:00', NOW))
        old = NOW - ha.BACKUP_MAX_AGE - timedelta(minutes=1)
        self.assertIn('no backup has been reported since', ha.backup_problem(f'ok {old.isoformat()}', NOW))

    def test_a_report_that_makes_no_sense_is_a_problem_and_is_not_repeated(self):
        for report in ('ok', 'ok never', 'fine 2026-12-16T11:00:00+00:00', 'ok 2026-12-16T11:00:00',
                       'ok 2026-12-17T12:00:00+00:00', 'ok 2026-12-16T11:00:00+00:00 C:/secret'):
            with self.subTest(report):
                self.assertEqual(ha.backup_problem(report, NOW), 'the last backup report could not be read')


class AlertTests(unittest.TestCase):
    def run_check(self, github, answer=GOOD, report=FRESH):
        self.lines = []

        def get(_url):
            if isinstance(answer, Exception):
                raise answer
            return answer
        return ha.check(ha.Issues('me/repo', 'me', github), 'u', report, get=get, sleep=lambda _: None, now=NOW,
                        out=self.lines.append)

    def test_healthy_opens_nothing(self):
        github = FakeGitHub()
        self.assertEqual(self.run_check(github), 0)
        self.assertEqual(github.issues, [])

    def test_one_outage_is_one_assigned_issue_that_closes_on_recovery(self):
        github = FakeGitHub()
        for _ in range(3):
            self.assertEqual(self.run_check(github, OSError()), 0)
        self.assertEqual(github.open_titles(), [ha.SITE_TITLE])
        self.assertEqual(len(github.issues), 1)
        self.assertEqual(github.issues[0]['assignees'], ['me'])
        self.run_check(github)
        self.assertEqual(github.open_titles(), [])
        self.assertIn('Working again', github.comments[0][1])
        self.run_check(github, OSError())  # a new outage is a new alert
        self.assertEqual(len(github.issues), 2)

    def test_site_and_backup_alert_separately(self):
        github = FakeGitHub()
        self.run_check(github, OSError(), 'failed 2026-12-16T11:00:00+00:00')
        self.assertEqual(github.open_titles(), [ha.SITE_TITLE, ha.BACKUP_TITLE])
        self.run_check(github, OSError())
        self.assertEqual(github.open_titles(), [ha.SITE_TITLE])

    def test_other_peoples_issues_neither_silence_an_alert_nor_get_closed(self):
        github = FakeGitHub((ha.SITE_TITLE, 'stranger'))
        self.run_check(github)
        self.assertEqual(github.open_titles(), [ha.SITE_TITLE])
        self.run_check(github, OSError())
        self.assertEqual(len(github.open_titles()), 2)

    def test_not_being_able_to_tell_changes_nothing_but_fails_the_run(self):
        github = FakeGitHub((ha.SITE_TITLE, ha.BOT))
        challenge = (403, {'cf-mitigated': 'challenge'}, b'')
        self.assertEqual(self.run_check(github, challenge, 'failed 2026-12-16T11:00:00+00:00'), 1)
        self.assertEqual(github.open_titles(), [ha.SITE_TITLE, ha.BACKUP_TITLE])  # backup still checked

    def test_github_refusing_fails_the_run(self):
        github = FakeGitHub()
        github.refuse = True
        self.assertEqual(self.run_check(github, OSError()), 1)

    def test_backups_are_not_judged_before_the_first_report(self):
        github = FakeGitHub()
        self.assertEqual(self.run_check(github, report=''), 0)
        self.assertEqual(github.issues, [])

    def test_the_test_alert_leaves_nothing_open(self):
        github = FakeGitHub()
        ha.send_test(ha.Issues('me/repo', 'me', github), out=lambda _: None)
        self.assertEqual((len(github.issues), github.open_titles()), (1, []))


if __name__ == '__main__':
    unittest.main()
