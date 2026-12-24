"""The local test server (tools/run_demo.py) keeps answering while other connections send nothing."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent


class SilentConnectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            self.port = probe.getsockname()[1]
        server = subprocess.Popen(
            [sys.executable, str(ROOT / 'tools' / 'run_demo.py'), '--port', str(self.port),
             '--db', str(Path(directory.name) / 'demo.sqlite'), '--mock-ocr', '--mock-notion'],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait, 10)
        self.addCleanup(server.kill)
        deadline = time.monotonic() + 30
        while True:
            try:
                if self.request('GET', '/api/public-config')[0] == 200:
                    return
            except OSError:
                pass
            self.assertIsNone(server.poll(), 'the test server exited')
            self.assertLess(time.monotonic(), deadline, 'the test server did not start')
            time.sleep(0.1)

    def request(self, method, path, body=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            headers = {'Content-Type': 'application/json', 'X-SettleTable-Action': '1',
                       'Origin': f'http://127.0.0.1:{self.port}'}
            connection.request(method, path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def hold(self, sent):
        """A connection that sends this much and then nothing."""
        connection = socket.create_connection(('127.0.0.1', self.port), timeout=5)
        self.addCleanup(connection.close)
        connection.sendall(sent)

    def create_meal(self, number):
        return self.request('POST', f'/api/meals/silent-{number}/bootstrap', {
            'participants': [{'id': 'alice', 'name': 'Alice', 'organizer': True}]})

    def test_requests_are_answered_beside_silent_connections(self):
        for sent in (b'', b'', b'', b'GET / HTTP/1.1\r\nHost: ',
                     b'POST /api/meals/x/bootstrap HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n'
                     b'X-SettleTable-Action: 1\r\nContent-Length: 50\r\n\r\n' % self.port):
            self.hold(sent)
        status, body = self.create_meal('alone')
        self.assertEqual(status, 201, body)
        # Each connection has its own thread, so writes really can meet in SQLite.
        with ThreadPoolExecutor(8) as pool:
            answers = list(pool.map(self.create_meal, range(24)))
        self.assertEqual([status for status, _ in answers], [201] * 24, answers)


if __name__ == '__main__':
    unittest.main()
