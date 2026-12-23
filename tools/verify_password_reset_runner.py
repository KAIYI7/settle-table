"""Local server for tools/verify_password_reset_flow.mjs: accounts on, and emails written to a file.

Loopback only. Never sends an email.
"""
import argparse
import json
from pathlib import Path
import sys
from wsgiref.simple_server import WSGIRequestHandler, make_server

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from settletable import accounts  # noqa: E402
from settletable.transport import SettleTableApp  # noqa: E402


class FileMailer:
    def __init__(self, path):
        self.path = path

    def send(self, to, subject, text):
        with open(self.path, 'a', encoding='utf-8') as out:
            out.write(json.dumps({'to': to, 'subject': subject, 'text': text}) + '\n')


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--db', required=True)
    parser.add_argument('--outbox', help='enable password reset and write its emails here')
    args = parser.parse_args()
    origin = f'http://127.0.0.1:{args.port}'
    google = accounts.google_config('123456789012-e2eplaceholderclient00.apps.googleusercontent.com',
                                    'GOCSPX-e2e-placeholder', origin + accounts.CALLBACK_PATH)
    app = SettleTableApp(args.db, allowed_hosts=(f'127.0.0.1:{args.port}',), server_origin=origin,
                         account_config=accounts.AccountConfig(google),
                         mailer=FileMailer(args.outbox) if args.outbox else None)
    with make_server('127.0.0.1', args.port, app, handler_class=QuietHandler) as server:
        server.serve_forever()


if __name__ == '__main__':
    main()
