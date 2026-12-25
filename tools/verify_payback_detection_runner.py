"""Run the multi-diner checkout demo server with payback mode on, against the stub bridge.

Browser-test only; see ``verify_checkout_demo_observed_multi_runner.py`` for what it starts. Adds one
nonce-protected route that makes the stub fail: /__stub_fail/{nonce}/{none|drop|lost|spent}.
"lost" creates the checkout, but SettleTable gets errors as answers, also when it reads the status.
"""
import os
import sys

os.environ['SETTLETABLE_CHECKOUT_DEMO_PAYBACK'] = 'true'
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import verify_checkout_demo_observed_multi_runner as base  # noqa: E402

base.stub.observed_count = 50
prefix = f'/__stub_fail/{base.nonce}/'
FAILURES = {'none': None, 'drop': 'drop', 'lost': None, 'spent': (409, {'error': 'OBSERVED_CHECKOUT_SPENT'})}
mode, create, find = 'none', base.stub._put, base.stub._get


def put(*args):
    answer = create(*args)
    return (503, {'error': 'STORE_UNAVAILABLE'}) if mode == 'lost' else answer


def get(*args):
    return (503, {'error': 'STORE_UNAVAILABLE'}) if mode == 'lost' else find(*args)


base.stub._put, base.stub._get = put, get


def make_server(host, port, application):
    def wrapped(environ, start_response):
        path = environ.get('PATH_INFO', '')
        if path.startswith(prefix):
            global mode
            mode = path[len(prefix):]
            base.stub.fail = FAILURES[mode]
            start_response('200 OK', [('Content-Type', 'text/plain'), ('Content-Length', '2')])
            return [b'ok']
        return application(environ, start_response)
    return base.make_server(host, port, wrapped)


base.run_demo.make_server = make_server
if __name__ == '__main__':
    base.run_demo.main()
