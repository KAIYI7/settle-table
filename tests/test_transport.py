"""Comprehensive unit, boundary, security, and integration tests for settletable.transport."""
from io import BytesIO
import http.cookies
import json
from pathlib import Path
import re
import tempfile
import unicodedata
import unittest

from settletable.transport import SettleTableApp, redact_log_string


class TransportTestClient:
    def __init__(self, app, origin='http://localhost:8000', host='localhost:8000'):
        self.app = app
        self.origin = origin
        self.host = host

    def request(self, method, path, body=None, headers=None, remote_addr='127.0.0.1'):
        hdrs = headers.copy() if headers else {}
        if '?' in path:
            path_part, query_part = path.split('?', 1)
        else:
            path_part, query_part = path, ''
        environ = {
            'REQUEST_METHOD': method,
            'PATH_INFO': path_part,
            'QUERY_STRING': query_part,
            'REMOTE_ADDR': remote_addr,
            'HTTP_HOST': self.host,
            'wsgi.version': (1, 0),
            'wsgi.url_scheme': 'http',
            'wsgi.input': BytesIO(b''),
            'wsgi.errors': BytesIO(),
            'wsgi.multithread': False,
            'wsgi.multiprocess': False,
            'wsgi.run_once': False,
        }

        # Apply default origin & action header for POST if not explicitly overridden
        if method == 'POST':
            if 'HTTP_ORIGIN' not in hdrs and 'HTTP_REFERER' not in hdrs and 'HTTP_AUTHORIZATION' not in hdrs:
                hdrs['HTTP_ORIGIN'] = self.origin
            if 'HTTP_X_SETTLETABLE_ACTION' not in hdrs:
                hdrs['HTTP_X_SETTLETABLE_ACTION'] = '1'

        if body is not None:
            if isinstance(body, (dict, list)):
                raw_body = json.dumps(body).encode('utf-8')
            elif isinstance(body, str):
                raw_body = body.encode('utf-8')
            else:
                raw_body = body
            environ['wsgi.input'] = BytesIO(raw_body)
            if 'CONTENT_LENGTH' not in hdrs and 'HTTP_TRANSFER_ENCODING' not in hdrs:
                environ['CONTENT_LENGTH'] = str(len(raw_body))

        for k, v in hdrs.items():
            environ[k] = v

        response_status = [None]
        response_headers = [None]

        def start_response(status, response_hdrs):
            response_status[0] = status
            response_headers[0] = dict(response_hdrs)

        chunks = self.app(environ, start_response)
        body_out = b''.join(chunks)

        status_code = int(response_status[0].split()[0])
        parsed_json = None
        try:
            parsed_json = json.loads(body_out.decode('utf-8'))
        except Exception:
            pass

        return {
            'status': status_code,
            'headers': response_headers[0],
            'body': body_out,
            'json': parsed_json,
        }

    def get(self, path, headers=None):
        return self.request('GET', path, headers=headers)

    def post(self, path, body=None, headers=None, remote_addr='127.0.0.1'):
        return self.request('POST', path, body=body, headers=headers, remote_addr=remote_addr)


class TransportTests(unittest.TestCase):
    def setUp(self):
        scratch = Path('.local/tests')
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / 'transport.sqlite'
        self.clock_val = 1000.0
        self.app = SettleTableApp(self.db_path, clock=lambda: self.clock_val)
        self.addCleanup(self.app.close)
        self.client = TransportTestClient(self.app)

    def test_missing_content_length_on_post(self):
        res = self.client.request('POST', '/api/meals/m1/bootstrap', body=b'foo', headers={'CONTENT_LENGTH': ''})
        self.assertEqual(res['status'], 411)
        self.assertEqual(res['json']['error'], 'missing_content_length')

    def test_payload_boundary_too_large(self):
        huge_body = b'a' * (1_048_576 + 1)
        res = self.client.post('/api/meals/m1/bootstrap', body=huge_body)
        self.assertEqual(res['status'], 413)
        self.assertEqual(res['json']['error'], 'payload_too_large')

    def test_smuggling_desync_both_length_and_chunked_rejected(self):
        res = self.client.request('POST', '/api/meals/m1/bootstrap', body=b'data',
                                  headers={'CONTENT_LENGTH': '4', 'HTTP_TRANSFER_ENCODING': 'chunked'})
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'malformed_request')

    def test_duplicate_json_keys_rejected(self):
        raw_json = '{"kind": "ReplaceReceipt", "command_id": "c1", "command_id": "c2"}'
        res = self.client.post('/api/meals/m1/apply', body=raw_json,
                               headers={'HTTP_AUTHORIZATION': 'Bearer ' + 'A'*43})
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'duplicate_key')

    def test_float_number_rejected(self):
        raw_json = '{"kind": "Finalize", "command_id": "c1", "expected_revision": 1.0}'
        res = self.client.post('/api/meals/m1/apply', body=raw_json,
                               headers={'HTTP_AUTHORIZATION': 'Bearer ' + 'A'*43})
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'invalid_number')

    def test_huge_integer_rejected(self):
        raw_json = f'{{"kind": "Finalize", "command_id": "c1", "expected_revision": {10**25}}}'
        res = self.client.post('/api/meals/m1/apply', body=raw_json,
                               headers={'HTTP_AUTHORIZATION': 'Bearer ' + 'A'*43})
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'invalid_number')

    def test_csrf_origin_mismatch(self):
        res = self.client.post('/api/meals/m1/bootstrap', body={'participants': []},
                               headers={'HTTP_ORIGIN': 'https://evil.com'})
        self.assertEqual(res['status'], 403)
        self.assertEqual(res['json']['error'], 'origin_mismatch')

        # Origin: null (sandboxed iframe) rejected
        res2 = self.client.post('/api/meals/m1/bootstrap', body={'participants': []},
                                headers={'HTTP_ORIGIN': 'null'})
        self.assertEqual(res2['status'], 403)
        self.assertEqual(res2['json']['error'], 'origin_mismatch')

    def test_csrf_missing_action_header(self):
        res = self.client.request('POST', '/api/meals/m1/bootstrap', body={'participants': []},
                                  headers={'HTTP_X_SETTLETABLE_ACTION': ''})
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'missing_action_header')

    def test_healthz_endpoint(self):
        res = self.client.get('/healthz')
        self.assertEqual(res['status'], 200)
        self.assertEqual(res['json'], {'ok': True, 'status': 'healthy'})
        self.assertEqual(res['headers']['Content-Type'], 'application/json; charset=utf-8')
        self.assertEqual(res['headers']['Cache-Control'], 'no-store')

        # Test /api/healthz alias
        res2 = self.client.get('/api/healthz')
        self.assertEqual(res2['status'], 200)
        self.assertEqual(res2['json'], {'ok': True, 'status': 'healthy'})

        # Verify /healthz succeeds even when Host header is an internal IP not in allowed_hosts
        foreign_client = TransportTestClient(self.app, host='10.0.0.42:8000')
        res3 = foreign_client.get('/healthz')
        self.assertEqual(res3['status'], 200)
        self.assertEqual(res3['json'], {'ok': True, 'status': 'healthy'})

    def test_wsgi_entrypoint_and_env_config(self):
        import os
        from settletable.wsgi import create_app
        old_env = os.environ.copy()
        try:
            os.environ['SETTLETABLE_DB_PATH'] = str(self.db_path)
            os.environ['SETTLETABLE_SERVER_ORIGIN'] = 'https://settletable.example.com'
            os.environ['SETTLETABLE_ALLOWED_HOSTS'] = 'settletable.example.com,internal.mesh'
            os.environ['SETTLETABLE_MOCK_NOTION'] = '1'
            os.environ['SETTLETABLE_MOCK_OCR'] = '1'
            os.environ['SETTLETABLE_ALLOW_SYNC_EXPORT'] = '1'

            wsgi_app = create_app()
            self.assertEqual(wsgi_app.server_origin, 'https://settletable.example.com')
            self.assertEqual(wsgi_app.allowed_hosts, {'settletable.example.com', 'internal.mesh'})
            self.assertTrue(wsgi_app.allow_sync_export)
            self.assertIsNotNone(wsgi_app.notion_client)
            self.assertIsNotNone(wsgi_app.ocr_engine)
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_host_header_validation(self):
        bad_client = TransportTestClient(self.app, host='attacker.com')
        res = bad_client.get('/api/invitations/' + 'A'*43)
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'invalid_host')

    def test_bootstrap_loopback_enforcement(self):
        res = self.client.post('/api/meals/m1/bootstrap', body={'participants': []},
                               remote_addr='198.51.100.1')
        self.assertEqual(res['status'], 403)
        self.assertEqual(res['json']['error'], 'forbidden')

    def test_actor_role_spoofing_rejected(self):
        res = self.client.post('/api/meals/m1/apply',
                               body={'kind': 'Finalize', 'command_id': 'c1', 'actor': 'hacker'},
                               headers={'HTTP_AUTHORIZATION': 'Bearer ' + 'A'*43})
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'invalid_input')

    def test_conflicting_credentials_rejected(self):
        res = self.client.get('/api/meals/m1/snapshot',
                              headers={'HTTP_COOKIE': 'settletable_session=' + 'A'*43,
                                       'HTTP_AUTHORIZATION': 'Bearer ' + 'B'*43})
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'conflicting_credentials')

    def test_unauthenticated_landing_get_is_idempotent_and_nonmutating(self):
        # 1. Bootstrap
        boot_res = self.client.post('/api/meals/m1/bootstrap', body={
            'participants': [{'id': 'O', 'name': 'Organizer', 'organizer': True},
                             {'id': 'D', 'name': 'Diner', 'organizer': False}]
        })
        self.assertEqual(boot_res['status'], 201)
        org_cred = boot_res['json']['sessions'][0]['credential']

        # 2. Issue invitation
        inv_res = self.client.post('/api/meals/m1/invitations',
                                   body={'participant_id': 'D', 'invite_ttl': 3600},
                                   headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(inv_res['status'], 201)
        token = inv_res['json']['token']

        # Snapshot before landing GETs
        snap_before = self.client.get('/api/meals/m1/snapshot',
                                      headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        rev_before = snap_before['json']['revision']

        # 3. GET landing multiple times -> all return valid=True, revision does NOT advance
        for _ in range(5):
            get_res = self.client.get(f'/api/invitations/{token}')
            self.assertEqual(get_res['status'], 200)
            self.assertTrue(get_res['json']['valid'])
            self.assertEqual(get_res['json']['meal_id'], 'm1')
            self.assertEqual(get_res['json']['participant_name'], 'Diner')

        snap_after = self.client.get('/api/meals/m1/snapshot',
                                     headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(snap_after['json']['revision'], rev_before)

    def test_end_to_end_http_meal_lifecycle(self):
        # 1. Bootstrap via loopback POST
        boot_res = self.client.post('/api/meals/m1/bootstrap', body={
            'participants': [
                {'id': 'O', 'name': 'Organizer', 'organizer': True},
                {'id': 'B', 'name': 'Bob', 'organizer': False},
            ]
        })
        self.assertEqual(boot_res['status'], 201)
        self.assertIn('Set-Cookie', boot_res['headers'])
        self.assertIn('HttpOnly; Secure; SameSite=Strict', boot_res['headers']['Set-Cookie'])
        org_cred = boot_res['json']['sessions'][0]['credential']

        # 2. Organizer issues invitation for Bob
        inv_res = self.client.post('/api/meals/m1/invitations',
                                   body={'participant_id': 'B', 'invite_ttl': 3600},
                                   headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(inv_res['status'], 201)
        token = inv_res['json']['token']

        # 3. Unauthenticated landing GET
        land_res = self.client.get(f'/api/invitations/{token}')
        self.assertEqual(land_res['status'], 200)
        self.assertTrue(land_res['json']['valid'])
        self.assertEqual(land_res['json']['participant_name'], 'Bob')

        # 4. Bob redeems invitation via POST
        redeem_res = self.client.post(f'/api/meals/m1/invitations/{token}/redeem', body={})
        self.assertEqual(redeem_res['status'], 200)
        self.assertEqual(redeem_res['json']['participant_id'], 'B')
        self.assertIn('Set-Cookie', redeem_res['headers'])
        cookie_hdr = redeem_res['headers']['Set-Cookie'].split(';')[0]
        bob_cred = cookie_hdr.split('=')[1]

        # Second redemption attempt fails with 400
        redeem_repeat = self.client.post(f'/api/meals/m1/invitations/{token}/redeem', body={})
        self.assertEqual(redeem_repeat['status'], 400)
        self.assertEqual(redeem_repeat['json']['error'], 'invalid_invitation')

        # 5. Organizer replaces receipt
        rcpt_cmd = {
            'kind': 'ReplaceReceipt',
            'command_id': 'cmd-rcpt',
            'expected_revision': 2,
            'expected_financial_revision': 0,
            'receipt': {
                'items': [
                    {'id': 'item-1', 'label': 'Shared Pizza', 'quantity': 1, 'line_sen': 3000},
                ],
                'adjustments': [],
            }
        }
        apply_res = self.client.post('/api/meals/m1/apply', body=rcpt_cmd,
                                     headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(apply_res['status'], 200)
        self.assertEqual(apply_res['json']['revision'], 3)

        # 6. Bob claims quantity 1 via cookie authentication
        claim_cmd = {
            'kind': 'SetOwnQuantity',
            'command_id': 'cmd-claim-bob',
            'item_id': 'item-1',
            'quantity': 1,
            'expected_item_revision': 1,
            'expected_financial_revision': 1,
        }
        bob_claim_res = self.client.post('/api/meals/m1/apply', body=claim_cmd,
                                         headers={'HTTP_COOKIE': f'settletable_session={bob_cred}'})
        self.assertEqual(bob_claim_res['status'], 200)
        self.assertEqual(bob_claim_res['json']['revision'], 4)

        # 7. Bob rotates session via cookie
        rotate_res = self.client.post('/api/meals/m1/session/rotate', body={},
                                      headers={'HTTP_COOKIE': f'settletable_session={bob_cred}'})
        self.assertEqual(rotate_res['status'], 200)
        # Defense: Cookie-authenticated browser rotation does NOT expose credential in JSON
        self.assertNotIn('credential', rotate_res['json'])
        self.assertEqual(rotate_res['json']['participant_id'], 'B')
        self.assertIn('Set-Cookie', rotate_res['headers'])
        cookie_parsed = http.cookies.SimpleCookie(rotate_res['headers']['Set-Cookie'])
        new_bob_cred = cookie_parsed['settletable_session'].value
        self.assertNotEqual(bob_cred, new_bob_cred)

        # Old Bob credential returns 401
        old_cred_res = self.client.get('/api/meals/m1/snapshot',
                                       headers={'HTTP_COOKIE': f'settletable_session={bob_cred}'})
        self.assertEqual(old_cred_res['status'], 401)
        self.assertEqual(old_cred_res['json']['error'], 'invalid_session')

        # New Bob credential succeeds
        new_cred_res = self.client.get('/api/meals/m1/snapshot',
                                       headers={'HTTP_COOKIE': f'settletable_session={new_bob_cred}'})
        self.assertEqual(new_cred_res['status'], 200)
        self.assertEqual(new_cred_res['json']['meal_id'], 'm1')

        # 8. Organizer rotates session -> MUST return 403 Forbidden
        org_rotate = self.client.post('/api/meals/m1/session/rotate', body={},
                                      headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(org_rotate['status'], 403)
        self.assertEqual(org_rotate['json']['error'], 'forbidden')

    def test_single_header_line_too_large(self):
        huge_val = 'A' * 4097
        res = self.client.get('/api/meals/m1/snapshot', headers={'HTTP_X_CUSTOM': huge_val})
        self.assertEqual(res['status'], 431)
        self.assertEqual(res['json']['error'], 'header_too_large')

    def test_total_headers_block_too_large(self):
        hdrs = {f'HTTP_X_HEADER_{i}': 'B' * 1000 for i in range(18)}
        res = self.client.get('/api/meals/m1/snapshot', headers=hdrs)
        self.assertEqual(res['status'], 431)
        self.assertEqual(res['json']['error'], 'header_too_large')

    def test_unhandled_key_error_returns_invalid_input(self):
        # 1. Bootstrap with participant missing 'id'
        res = self.client.post('/api/meals/m1/bootstrap', body={
            'participants': [{'name': 'NoID', 'organizer': True}]
        })
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'invalid_input')

        # 2. Bootstrap properly
        boot = self.client.post('/api/meals/m1/bootstrap', body={
            'participants': [{'id': 'O', 'name': 'Org', 'organizer': True}]
        })
        org_cred = boot['json']['sessions'][0]['credential']

        # 3. ReplaceReceipt with item missing required field 'id'
        res = self.client.post('/api/meals/m1/apply', body={
            'kind': 'ReplaceReceipt',
            'command_id': 'cmd-bad-item',
            'receipt': {
                'items': [{'label': 'NoID', 'line_sen': 1000}],
            }
        }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'invalid_input')

    def test_replace_receipt_with_adjustments_missing_rationale_and_negative_rounding(self):
        boot = self.client.post('/api/meals/m-adj/bootstrap', body={
            'participants': [{'id': 'O', 'name': 'Org', 'organizer': True}]
        })
        org_cred = boot['json']['sessions'][0]['credential']

        # ReplaceReceipt with adjustments missing 'rationale' and including BNM negative rounding
        res = self.client.post('/api/meals/m-adj/apply', body={
            'kind': 'ReplaceReceipt',
            'command_id': 'cmd-adj-test',
            'expected_revision': 0,
            'expected_financial_revision': 0,
            'receipt': {
                'items': [
                    {'id': 'it-1', 'label': 'Chicken Rice', 'quantity': 1, 'line_sen': 1200},
                    {'id': 'it-2', 'label': 'Ice Lemon Tea', 'quantity': 1, 'line_sen': 320},
                ],
                'subtotal_sen': 1520,
                'total_sen': 1670,
                'adjustments': [
                    {'id': 'adj-1', 'label': 'Service Charge', 'kind': 'service', 'amount_sen': 152},
                    {'id': 'adj-2', 'label': 'Rounding Adjustment', 'kind': 'rounding', 'amount_sen': -2},
                ],
                'included_tax_sen': 0,
            }
        }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(res['status'], 200)
        self.assertEqual(res['json']['revision'], 1)
        self.assertEqual(res['json']['financial_revision'], 1)

        # Snapshot check to confirm adjustments have valid non-empty rationale and correct eligible_item_ids
        snap = self.client.get('/api/meals/m-adj/snapshot', headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(snap['status'], 200)
        rcpt = snap['json']['receipt']
        self.assertEqual(len(rcpt['adjustments']), 2)
        adj_service = next(a for a in rcpt['adjustments'] if a['kind'] == 'service')
        adj_rounding = next(a for a in rcpt['adjustments'] if a['kind'] == 'rounding')
        self.assertEqual(adj_service['amount_sen'], 152)
        self.assertEqual(adj_service['rationale'], 'Service Charge adjustment')
        self.assertEqual(sorted(adj_service['eligible_item_ids']), ['it-1', 'it-2'])
        self.assertEqual(adj_rounding['amount_sen'], -2)
        self.assertEqual(adj_rounding['rationale'], 'Rounding Adjustment adjustment')
        self.assertEqual(sorted(adj_rounding['eligible_item_ids']), ['it-1', 'it-2'])

    def test_legacy_scope_replay_only_and_dynamic_scope_correction(self):
        boot = self.client.post('/api/meals/m-scope/bootstrap', body={
            'participants': [{'id': 'O', 'name': 'Org', 'organizer': True}]})
        cred = boot['json']['sessions'][0]['credential']
        headers = {'HTTP_AUTHORIZATION': f'Bearer {cred}'}
        receipt = {'items': [{'id': 'a', 'label': 'A', 'quantity': 1, 'line_sen': 1000}],
                   'subtotal_sen': 1000, 'total_sen': 1100,
                   'adjustments': [{'id': 'fee', 'label': 'Service', 'kind': 'service', 'amount_sen': 100}]}
        cmd = {'kind': 'ReplaceReceipt', 'command_id': 'legacy', 'expected_revision': 0,
               'expected_financial_revision': 0, 'receipt': receipt}
        self.assertEqual(self.client.post('/api/meals/m-scope/apply', body=cmd, headers=headers)['status'], 200)
        # Historically explicit empty and foreign scopes normalized identically to omitted scope.
        for scope in ([], ['foreign'], '', 0, False, {}, 'az', {'a': 1, 'z': 2}):
            retry = {**cmd, 'receipt': {**receipt, 'adjustments': [{**receipt['adjustments'][0], 'eligible_item_ids': scope}]}}
            self.assertEqual(self.client.post('/api/meals/m-scope/apply', body=retry, headers=headers)['status'], 200)
            retry['command_id'] = 'new-invalid'
            retry['expected_revision'] = retry['expected_financial_revision'] = 1
            self.assertNotEqual(self.client.post('/api/meals/m-scope/apply', body=retry, headers=headers)['status'], 200)
        expanded = {**receipt, 'items': receipt['items'] + [{'id': 'b', 'label': 'B', 'quantity': 1, 'line_sen': 500}],
                    'subtotal_sen': 1500, 'total_sen': 1600,
                    'adjustments': [{**receipt['adjustments'][0], 'eligible_item_ids': ['a'], 'scope_mode': 'all_items'}]}
        change = {'kind': 'ReplaceReceipt', 'command_id': 'dynamic', 'expected_revision': 1,
                  'expected_financial_revision': 1, 'receipt': expanded}
        self.assertEqual(self.client.post('/api/meals/m-scope/apply', body=change, headers=headers)['status'], 200)
        snap = self.client.get('/api/meals/m-scope/snapshot', headers=headers)['json']
        fee = snap['receipt']['adjustments'][0]
        self.assertEqual(fee['eligible_item_ids'], ['a', 'b'])
        self.assertEqual((fee['scope_mode'], fee['amount_sen']), ('all_items', 100))
        # Removing an item updates dynamic scope, without altering the printed amount.
        removed = {**expanded, 'items': [expanded['items'][1]], 'subtotal_sen': 500, 'total_sen': 600}
        correction = {'kind': 'ReplaceReceipt', 'command_id': 'remove', 'expected_revision': 2,
                      'expected_financial_revision': 2, 'receipt': removed}
        self.assertEqual(self.client.post('/api/meals/m-scope/apply', body=correction, headers=headers)['status'], 200)
        snap = self.client.get('/api/meals/m-scope/snapshot', headers=headers)['json']
        self.assertEqual(snap['receipt']['adjustments'][0]['eligible_item_ids'], ['b'])
        self.assertEqual(snap['receipt']['adjustments'][0]['amount_sen'], 100)
        # Fixed mode must have an explicit, valid, nonempty scope.
        for bad_scope in (None, [], ['missing']):
            bad_receipt = {**removed, 'adjustments': [{**removed['adjustments'][0],
                           'scope_mode': 'fixed_items', 'eligible_item_ids': bad_scope}]}
            bad = {'kind': 'ReplaceReceipt', 'command_id': 'bad-fixed', 'expected_revision': 3,
                   'expected_financial_revision': 3, 'receipt': bad_receipt}
            self.assertNotEqual(self.client.post('/api/meals/m-scope/apply', body=bad, headers=headers)['status'], 200)
            self.assertEqual(self.client.get('/api/meals/m-scope/snapshot', headers=headers)['json']['revision'], 3)
        fixed_receipt = {**removed, 'adjustments': [{**removed['adjustments'][0],
                         'scope_mode': 'fixed_items', 'eligible_item_ids': ['b']}]}
        fixed = {'kind': 'ReplaceReceipt', 'command_id': 'fixed', 'expected_revision': 3,
                 'expected_financial_revision': 3, 'receipt': fixed_receipt}
        self.assertEqual(self.client.post('/api/meals/m-scope/apply', body=fixed, headers=headers)['status'], 200)
        fixed_added = {**fixed_receipt, 'items': fixed_receipt['items'] + [{'id': 'c', 'label': 'C', 'quantity': 1, 'line_sen': 500}],
                       'subtotal_sen': 1000, 'total_sen': 1100}
        fixed_add = {**fixed, 'command_id': 'fixed-add', 'expected_revision': 4,
                     'expected_financial_revision': 4, 'receipt': fixed_added}
        self.assertEqual(self.client.post('/api/meals/m-scope/apply', body=fixed_add, headers=headers)['status'], 200)
        snap = self.client.get('/api/meals/m-scope/snapshot', headers=headers)['json']
        self.assertEqual(snap['receipt']['adjustments'][0]['eligible_item_ids'], ['b'])

        for omitted in ({}, {'eligible_item_ids': None}):
            legacy_adj = {k: v for k, v in fixed_added['adjustments'][0].items()
                          if k not in ('eligible_item_ids', 'scope_mode')}
            legacy_adj.update(omitted)
            attempt = {**fixed_add, 'command_id': 'omitted-scope', 'expected_revision': 5,
                       'expected_financial_revision': 5,
                       'receipt': {**fixed_added, 'adjustments': [legacy_adj]}}
            self.assertNotEqual(self.client.post('/api/meals/m-scope/apply', body=attempt, headers=headers)['status'], 200)
            self.assertEqual(self.client.get('/api/meals/m-scope/snapshot', headers=headers)['json']['revision'], 5)

    def test_logging_and_secret_redaction(self):
        logs = []
        app_with_logger = SettleTableApp(self.db_path, clock=lambda: self.clock_val, logger=logs.append)
        self.addCleanup(app_with_logger.close)
        client = TransportTestClient(app_with_logger)

        # GET request with token in URL
        token = 'A' * 43
        res = client.get(f'/api/invitations/{token}')
        self.assertEqual(res['status'], 200)
        self.assertTrue(any('/api/invitations/[REDACTED]' in log for log in logs))
        self.assertFalse(any(token in log for log in logs))

        # Test redact_log_string directly
        raw = f"GET /api/meals/m1/invitations/{token} Bearer secret123 settletable_session=secret456"
        redacted = redact_log_string(raw)
        self.assertNotIn('secret123', redacted)
        self.assertNotIn('secret456', redacted)
        self.assertNotIn(token, redacted)
        self.assertIn('[REDACTED]', redacted)

        # Test claim token redactions in query string and JSON payloads
        claim_raw = f'GET /api/meals/m1/join-requests/req-1?claim_token={token} {{"claim_token": "{token}"}}'
        claim_redacted = redact_log_string(claim_raw)
        self.assertNotIn(token, claim_redacted)
        self.assertIn('?claim_token=[REDACTED]', claim_redacted)
        self.assertIn('"token":"[REDACTED]"', claim_redacted)

        # Test organizer claim paths redactions directly
        self.assertEqual(
            redact_log_string(f'/api/organizer-claims/{token}'),
            '/api/organizer-claims/[REDACTED]'
        )
        self.assertEqual(
            redact_log_string(f'/api/meals/dinner-1/organizer-claims/{token}/claim'),
            '/api/meals/dinner-1/organizer-claims/[REDACTED]/claim'
        )
        self.assertEqual(
            redact_log_string(f'/claim-organizer/{token}'),
            '/claim-organizer/[REDACTED]'
        )
        self.assertEqual(
            redact_log_string(f'/claim/{token}'),
            '/claim/[REDACTED]'
        )
        self.assertEqual(
            redact_log_string(f'/invite/{token}'),
            '/invite/[REDACTED]'
        )
        self.assertEqual(
            redact_log_string(f'/api/meals/dinner-1/invitations/{token}/redeem'),
            '/api/meals/dinner-1/invitations/[REDACTED]/redeem'
        )
        inv_payload_raw = f'{{"invitation_token": "{token}"}}'
        self.assertIn('"token":"[REDACTED]"', redact_log_string(inv_payload_raw))
        self.assertEqual(
            redact_log_string(f'/api/meals/m1/snapshot?token={token}'),
            '/api/meals/m1/snapshot?token=[REDACTED]'
        )

    def test_case_insensitive_bearer_header(self):
        boot = self.client.post('/api/meals/m1/bootstrap', body={
            'participants': [{'id': 'O', 'name': 'Org', 'organizer': True}]
        })
        org_cred = boot['json']['sessions'][0]['credential']

        res = self.client.get('/api/meals/m1/snapshot',
                              headers={'HTTP_AUTHORIZATION': f'bearer {org_cred}'})
        self.assertEqual(res['status'], 200)
        self.assertEqual(res['json']['meal_id'], 'm1')

    def test_unicode_nfc_duplicate_keys_rejected(self):
        # 'e\u0301' (decomposed é) vs '\u00e9' (composed é)
        decomposed = "e\u0301"
        composed = "\u00e9"
        self.assertNotEqual(decomposed, composed)
        self.assertEqual(unicodedata.normalize('NFC', decomposed), unicodedata.normalize('NFC', composed))

        body_str = f'{{"{decomposed}": 1, "{composed}": 2}}'
        res = self.client.post('/api/meals/m1/bootstrap', body=body_str)
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'duplicate_key')

    def test_json_nesting_depth_limit(self):
        # 11 levels of nesting
        nested = {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"i": {"j": {"k": 1}}}}}}}}}}}
        res = self.client.post('/api/meals/m1/bootstrap', body=nested)
        self.assertEqual(res['status'], 400)
        self.assertEqual(res['json']['error'], 'malformed_json')

    def test_bootstrap_proxy_forwarding_headers_rejected(self):
        # A reverse proxy forwarding remote traffic to 127.0.0.1 must NOT bypass loopback restriction
        proxy_hdrs = [
            {'HTTP_X_FORWARDED_FOR': '203.0.113.195'},
            {'HTTP_X_REAL_IP': '203.0.113.195'},
            {'HTTP_FORWARDED': 'for=203.0.113.195;proto=http'},
            {'HTTP_X_FORWARDED_HOST': 'external-tunnel.example.com'},
            {'HTTP_X_FORWARDED_PROTO': 'https'},
        ]
        for h in proxy_hdrs:
            res = self.client.post('/api/meals/m1/bootstrap', body={
                'participants': [{'id': 'O', 'name': 'Org', 'organizer': True}]
            }, headers=h, remote_addr='127.0.0.1')
            self.assertEqual(res['status'], 403)
            self.assertEqual(res['json']['error'], 'forbidden')

    def test_bootstrap_never_leaks_all_participant_credentials(self):
        # Even if multiple participants are declared at bootstrap, only the organizer session is returned
        boot = self.client.post('/api/meals/m1/bootstrap', body={
            'participants': [
                {'id': 'O', 'name': 'Organizer', 'organizer': True},
                {'id': 'D1', 'name': 'Diner 1', 'organizer': False},
                {'id': 'D2', 'name': 'Diner 2', 'organizer': False},
            ]
        })
        self.assertEqual(boot['status'], 201)
        sessions = boot['json']['sessions']
        self.assertEqual(len(sessions), 1)
        session_participants = [s['participant_id'] for s in sessions]
        self.assertEqual(session_participants, ['O'])
        self.assertNotIn('D1', session_participants)
        self.assertNotIn('D2', session_participants)

    def test_session_rotation_bearer_returns_credential_in_json(self):
        boot = self.client.post('/api/meals/m1/bootstrap', body={
            'participants': [
                {'id': 'O', 'name': 'Org', 'organizer': True},
                {'id': 'D', 'name': 'Diner', 'organizer': False},
            ]
        })
        org_cred = boot['json']['sessions'][0]['credential']

        # Issue and redeem invitation for D
        inv = self.client.post('/api/meals/m1/invitations', body={'participant_id': 'D'},
                               headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        token = inv['json']['token']
        redeem = self.client.post(f'/api/meals/m1/invitations/{token}/redeem', body={})
        cookie_header = redeem['headers']['Set-Cookie']
        diner_cred = http.cookies.SimpleCookie(cookie_header)['settletable_session'].value

        # Rotate using Bearer header (programmatic client context)
        rotate_res = self.client.post('/api/meals/m1/session/rotate', body={},
                                      headers={'HTTP_AUTHORIZATION': f'Bearer {diner_cred}'})
        self.assertEqual(rotate_res['status'], 200)
        self.assertIn('credential', rotate_res['json'])
        self.assertEqual(rotate_res['json']['participant_id'], 'D')
        self.assertNotEqual(rotate_res['json']['credential'], diner_cred)

    def test_session_clear_endpoint_clears_cookie_safely(self):
        # 1. Bootstrap to get a valid session
        boot = self.client.post('/api/meals/m-clear/bootstrap', body={
            'participants': [{'id': 'O', 'name': 'Org', 'organizer': True}]
        })
        self.assertEqual(boot['status'], 201)
        cookie_header = boot['headers']['Set-Cookie']
        self.assertIn('settletable_session=', cookie_header)
        org_cred = boot['json']['sessions'][0]['credential']

        # 2. Verify snapshot works with cookie
        snap = self.client.get('/api/meals/m-clear/snapshot', headers={'HTTP_COOKIE': f'settletable_session={org_cred}'})
        self.assertEqual(snap['status'], 200)
        self.assertEqual(snap['json']['current_participant_id'], 'O')

        # 3. Call POST /api/session/clear
        clear_res = self.client.post('/api/session/clear', body={}, headers={'HTTP_COOKIE': f'settletable_session={org_cred}'})
        self.assertEqual(clear_res['status'], 200)
        self.assertEqual(clear_res['json'], {'ok': True, 'cleared': True})
        set_cookie = clear_res['headers']['Set-Cookie']
        self.assertIn('settletable_session=', set_cookie)
        self.assertIn('Max-Age=0', set_cookie)
        self.assertIn('HttpOnly', set_cookie)
        self.assertIn('SameSite=Strict', set_cookie)

        # 4. Also test POST /api/meals/{meal_id}/session/exit
        exit_res = self.client.post('/api/meals/m-clear/session/exit', body={}, headers={'HTTP_COOKIE': f'settletable_session={org_cred}'})
        self.assertEqual(exit_res['status'], 200)
        self.assertEqual(exit_res['json'], {'ok': True, 'cleared': True})
        self.assertIn('Max-Age=0', exit_res['headers']['Set-Cookie'])

        # 5. Snapshot without cookie fails with 401
        unauth_snap = self.client.get('/api/meals/m-clear/snapshot')
        self.assertEqual(unauth_snap['status'], 401)

    def test_static_index_html_serving(self):
        res = self.client.get('/')
        self.assertEqual(res['status'], 200)
        self.assertEqual(res['headers']['Content-Type'], 'text/html; charset=utf-8')
        self.assertEqual(res['headers']['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(res['headers']['Referrer-Policy'], 'no-referrer')
        self.assertEqual(res['headers']['Cache-Control'], 'no-store, no-cache, must-revalidate')
        self.assertIn("default-src 'self'", res['headers']['Content-Security-Policy'])
        self.assertIn("img-src 'self' data: blob:", res['headers']['Content-Security-Policy'])
        self.assertIn(b'<!DOCTYPE html>', res['body'])
        self.assertIn(b'SettleTable', res['body'])

    def test_static_invite_shell_serving(self):
        # 43-character invitation token path serves HTML shell for client-side routing
        dummy_token = 'A' * 43
        res = self.client.get(f'/invite/{dummy_token}')
        self.assertEqual(res['status'], 200)
        self.assertEqual(res['headers']['Content-Type'], 'text/html; charset=utf-8')
        self.assertEqual(res['headers']['Cache-Control'], 'no-store, no-cache, must-revalidate')
        self.assertIn(b'<!DOCTYPE html>', res['body'])

        # Invalid token format returns 404
        bad_res = self.client.get('/invite/short_token')
        self.assertEqual(bad_res['status'], 404)

    def test_static_asset_serving_and_mimes(self):
        # style.css
        res_css = self.client.get('/static/style.css')
        self.assertEqual(res_css['status'], 200)
        self.assertEqual(res_css['headers']['Content-Type'], 'text/css; charset=utf-8')
        self.assertEqual(res_css['headers']['X-Content-Type-Options'], 'nosniff')
        self.assertIn(b':root', res_css['body'])

        # app.js
        res_js = self.client.get('/static/app.js')
        self.assertEqual(res_js['status'], 200)
        self.assertEqual(res_js['headers']['Content-Type'], 'application/javascript; charset=utf-8')
        self.assertEqual(res_js['headers']['X-Content-Type-Options'], 'nosniff')
        self.assertIn(b'SettleTable', res_js['body'])

        # logo.png & /favicon.ico
        res_fav = self.client.get('/static/logo.png')
        self.assertEqual(res_fav['status'], 200)
        self.assertEqual(res_fav['headers']['Content-Type'], 'image/png')
        self.assertTrue(res_fav['body'].startswith(b'\x89PNG'))

        res_ico = self.client.get('/favicon.ico')
        self.assertEqual(res_ico['status'], 200)
        self.assertEqual(res_ico['headers']['Content-Type'], 'image/png')

    def test_static_path_traversal_and_unknown_file_rejected(self):
        # Unknown file in static allowlist returns 404
        res_unknown = self.client.get('/static/unknown.txt')
        self.assertEqual(res_unknown['status'], 404)
        self.assertEqual(res_unknown['json']['error'], 'not_found')

        # Path traversal attempts fail regex matching and return 404
        res_trav1 = self.client.get('/static/../transport.py')
        self.assertEqual(res_trav1['status'], 404)

        res_trav2 = self.client.get('/static/%2e%2e%2ftransport.py')
        self.assertEqual(res_trav2['status'], 404)

    def test_html_shells_reference_content_versioned_assets(self):
        # Cloudflare turns the origin's no-cache on /static/* into a 4-hour browser cache,
        # so every HTML shell must name each asset by its current content hash.
        from settletable.transport import STATIC_DIR, content_version
        expected = {
            name: content_version((STATIC_DIR / name).read_bytes())
            for name in ('style.css', 'app.js', 'logo.png')
        }
        shells = ['/', '/invite/' + 'A' * 43, '/join/m1', '/claim/' + 'B' * 43,
                  '/claim-organizer/' + 'C' * 43]
        for shell in shells:
            with self.subTest(shell=shell):
                res = self.client.get(shell)
                self.assertEqual(res['status'], 200)
                self.assertEqual(res['headers']['Cache-Control'], 'no-store, no-cache, must-revalidate')
                body = res['body'].decode('utf-8')
                for name, version in expected.items():
                    self.assertIn(f'"/static/{name}?v={version}"', body)
                    self.assertNotIn(f'/static/{name}"', body)
                    self.assertNotIn(f"/static/{name}'", body)

    def test_service_worker_names_the_files_of_this_exact_build(self):
        from settletable.transport import STATIC_DIR, content_version
        res = self.client.get('/sw.js')
        self.assertEqual(res['status'], 200)
        self.assertEqual(res['headers']['Content-Type'], 'application/javascript; charset=utf-8')
        # A copy held by Cloudflare would keep browsers on an old build.
        self.assertEqual(res['headers']['Cache-Control'], 'no-store')
        body, shell = res['body'].decode('utf-8'), self.client.get('/')['body']
        self.assertIn(f"'settletable-{content_version(shell)}'", body)
        self.assertNotIn('__SHELL_VERSION__', body)
        for name in ('style.css', 'app.js', 'logo.png'):
            url = f'/static/{name}?v={content_version((STATIC_DIR / name).read_bytes())}'
            self.assertIn(f"'{url}'", body)
            self.assertIn(f'"{url}"', shell.decode('utf-8'))  # the worker refuses a shell without it
        # Only served from the root, where it covers every page.
        self.assertEqual(self.client.get('/static/sw.js')['status'], 404)

    def test_manifest_lists_icons_of_the_stated_size(self):
        res = self.client.get('/manifest.webmanifest')
        self.assertEqual(res['status'], 200)
        self.assertEqual(res['headers']['Content-Type'], 'application/manifest+json; charset=utf-8')
        self.assertIn(b'<link rel="manifest" href="/manifest.webmanifest">', self.client.get('/')['body'])
        manifest = json.loads(res['body'])
        self.assertEqual((manifest['start_url'], manifest['display']), ('/', 'standalone'))
        self.assertEqual([icon['sizes'] for icon in manifest['icons']], ['192x192', '512x512'])
        for icon in manifest['icons']:
            png = self.client.get(icon['src'])
            self.assertEqual((png['status'], png['headers']['Content-Type']), (200, 'image/png'))
            self.assertIn('immutable', png['headers']['Cache-Control'])
            width = int.from_bytes(png['body'][16:20], 'big')
            self.assertEqual(icon['sizes'], f'{width}x{width}')

    def test_privacy_page_is_public_static_and_linked_from_the_shell(self):
        # Google's consent screen links here, so it must load signed out and without JavaScript.
        from settletable.transport import STATIC_DIR, content_version
        for path in ('/privacy', '/privacy/'):
            with self.subTest(path=path):
                res = self.client.get(path)
                self.assertEqual(res['status'], 200)
                self.assertEqual(res['headers']['Content-Type'], 'text/html; charset=utf-8')
                self.assertEqual(res['headers']['Cache-Control'], 'no-store, no-cache, must-revalidate')
                self.assertIn('Content-Security-Policy', res['headers'])
        body = res['body'].decode('utf-8')
        self.assertIn('<h1>Privacy Policy</h1>', body)
        self.assertIn('Google Sign-In', body)
        self.assertIn('id="deletion"', body)
        self.assertIn('mailto:privacy@kybuilds.com', body)
        self.assertNotIn('<script', body)
        version = content_version((STATIC_DIR / 'style.css').read_bytes())
        self.assertIn(f'"/static/style.css?v={version}"', body)
        self.assertIn('href="/privacy"', self.client.get('/')['body'].decode('utf-8'))
        # Only the exact route serves it.
        self.assertEqual(self.client.get('/privacy/x')['status'], 404)
        self.assertEqual(self.client.get('/static/privacy.html')['status'], 404)

    def test_terms_page_is_public_static_and_linked(self):
        for path in ('/terms', '/terms/'):
            with self.subTest(path=path):
                res = self.client.get(path)
                self.assertEqual(res['status'], 200)
                self.assertEqual(res['headers']['Content-Type'], 'text/html; charset=utf-8')
                self.assertIn('Content-Security-Policy', res['headers'])
        body = res['body'].decode('utf-8')
        self.assertIn('<h1>Terms of Service</h1>', body)
        self.assertIn('href="/privacy#deletion"', body)
        self.assertNotIn('<script', body)
        self.assertRegex(body, r'"/static/style\.css\?v=[0-9a-f]+"')
        for page in ('/', '/privacy'):
            self.assertIn('href="/terms"', self.client.get(page)['body'].decode('utf-8'))
        self.assertEqual(self.client.get('/terms/x')['status'], 404)
        self.assertEqual(self.client.get('/static/terms.html')['status'], 404)

    def test_home_page_says_what_the_app_does_without_javascript(self):
        from settletable.transport import STATIC_DIR
        body = self.client.get('/')['body'].decode('utf-8')
        self.assertIn('<meta name="description" content="SettleTable splits a restaurant bill', body)
        static_text = re.findall('<p>(.*?)</p>', body.split('<noscript>')[1].split('</noscript>')[0])
        self.assertIn('let everyone pick what they ate', static_text[0])
        # The script draws the same two statements, so they cannot drift apart.
        script = (STATIC_DIR / 'app.js').read_text(encoding='utf-8')
        for text in static_text[:2]:
            self.assertIn(text, script)

    def test_head_answers_like_get_without_a_body_on_public_pages_only(self):
        for path in ('/', '/privacy', '/terms'):
            with self.subTest(path=path):
                head, get = self.client.request('HEAD', path), self.client.get(path)
                self.assertEqual(head['status'], 200)
                self.assertEqual(head['headers'], get['headers'])
                self.assertEqual(head['body'], b'')
        for path in ('/api/public-config', '/api/my-meals', '/static/app.js', '/nope'):
            with self.subTest(path=path):
                head = self.client.request('HEAD', path)
                self.assertNotEqual(head['status'], 200)
                self.assertEqual(head['body'], b'')

    def test_versioned_asset_is_immutable_only_for_matching_hash(self):
        from settletable.transport import STATIC_DIR, content_version
        body = (STATIC_DIR / 'app.js').read_bytes()
        current = content_version(body)

        res = self.client.get(f'/static/app.js?v={current}')
        self.assertEqual(res['status'], 200)
        self.assertEqual(res['headers']['Cache-Control'], 'public, max-age=31536000, immutable')
        self.assertEqual(res['body'], body)

        # A stale or bogus version still gets the current file, but never a long cache:
        # otherwise a cache could pin today's content under yesterday's URL.
        for query in ('?v=0000000000000000', '?v=', '?v=' + current + 'x', '?x=1', ''):
            with self.subTest(query=query):
                other = self.client.get('/static/app.js' + query)
                self.assertEqual(other['status'], 200)
                self.assertEqual(other['headers']['Cache-Control'], 'no-store')
                self.assertEqual(other['body'], body)
        # Only the first v counts, and the hash comparison is exact (no case folding).
        self.assertEqual(self.client.get(f'/static/app.js?v={current}&v=0')['headers']['Cache-Control'],
                         'public, max-age=31536000, immutable')
        self.assertEqual(self.client.get(f'/static/app.js?v=0&v={current}')['headers']['Cache-Control'],
                         'no-store')
        if current != current.upper():
            self.assertEqual(self.client.get(f'/static/app.js?v={current.upper()}')['headers']['Cache-Control'],
                             'no-store')
        # The unversioned /favicon.ico alias keeps its revalidating cache.
        self.assertEqual(self.client.get('/favicon.ico')['headers']['Cache-Control'], 'no-cache')

        # Versioning never widens the static allow-list.
        self.assertEqual(self.client.get(f'/static/unknown.txt?v={current}')['status'], 404)

    def test_asset_version_follows_content_changes(self):
        import os, shutil, tempfile
        from unittest import mock
        from settletable import transport
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        for name in ('index.html', 'style.css', 'app.js', 'logo.png'):
            shutil.copy(transport.STATIC_DIR / name, tmp / name)
        with mock.patch.object(transport, 'STATIC_DIR', tmp), \
                mock.patch.dict(transport._asset_version_cache, clear=True):
            before = self.client.get('/')['body']
            old_version = transport.content_version((tmp / 'app.js').read_bytes())
            st = os.stat(tmp / 'app.js')
            (tmp / 'app.js').write_bytes((tmp / 'app.js').read_bytes() + b'\n// changed\n')
            os.utime(tmp / 'app.js', ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            after = self.client.get('/')['body']
            new_version = transport.content_version((tmp / 'app.js').read_bytes())
            # After a deploy, the old URL must not be cached; the new one is immutable.
            stale = self.client.get(f'/static/app.js?v={old_version}')
            fresh = self.client.get(f'/static/app.js?v={new_version}')
        self.assertNotEqual(old_version, new_version)
        self.assertEqual(stale['headers']['Cache-Control'], 'no-store')
        self.assertTrue(stale['body'].endswith(b'// changed\n'))
        self.assertEqual(fresh['headers']['Cache-Control'], 'public, max-age=31536000, immutable')
        self.assertNotEqual(before, after)
        self.assertIn(f'/static/app.js?v={new_version}'.encode(), after)

    def test_snapshot_returns_authenticated_participant_context(self):
        boot = self.client.post('/api/meals/m1/bootstrap', body={
            'participants': [
                {'id': 'O', 'name': 'Organizer', 'organizer': True},
                {'id': 'D', 'name': 'Diner', 'organizer': False},
            ]
        })
        org_cred = boot['json']['sessions'][0]['credential']

        # Organizer snapshot
        snap_org = self.client.get('/api/meals/m1/snapshot',
                                   headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(snap_org['status'], 200)
        self.assertTrue(snap_org['json']['ok'])
        self.assertEqual(snap_org['json']['current_participant_id'], 'O')
        self.assertTrue(snap_org['json']['is_organizer'])

        # Invite and redeem for Diner
        inv = self.client.post('/api/meals/m1/invitations', body={'participant_id': 'D'},
                               headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        token = inv['json']['token']
        redeem = self.client.post(f'/api/meals/m1/invitations/{token}/redeem', body={})
        cookie_header = redeem['headers']['Set-Cookie']
        cookie_val = http.cookies.SimpleCookie(cookie_header)['settletable_session'].value

        # Diner snapshot via cookie
        snap_diner = self.client.get('/api/meals/m1/snapshot',
                                     headers={'HTTP_COOKIE': f'settletable_session={cookie_val}'})
        self.assertEqual(snap_diner['status'], 200)
        self.assertTrue(snap_diner['json']['ok'])
        self.assertEqual(snap_diner['json']['current_participant_id'], 'D')
        self.assertFalse(snap_diner['json']['is_organizer'])

    def test_assign_participant_quantity_endpoint(self):
        boot = self.client.post('/api/meals/m1/bootstrap', body={
            'participants': [
                {'id': 'O', 'name': 'Organizer', 'organizer': True},
                {'id': 'D', 'name': 'Diner', 'organizer': False},
            ]
        })
        org_cred = boot['json']['sessions'][0]['credential']

        # Organizer sets receipt
        rcpt_cmd = {
            'kind': 'ReplaceReceipt',
            'command_id': 'cmd-rcpt',
            'expected_revision': 0,
            'expected_financial_revision': 0,
            'receipt': {
                'items': [{'id': 'item-1', 'label': 'Noodles', 'quantity': 2, 'line_sen': 1200}],
                'subtotal_sen': 1200,
                'total_sen': 1200,
            }
        }
        self.client.post('/api/meals/m1/apply', body=rcpt_cmd,
                         headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})

        # Diner obtains session via invite
        inv = self.client.post('/api/meals/m1/invitations', body={'participant_id': 'D'},
                               headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        token = inv['json']['token']
        redeem = self.client.post(f'/api/meals/m1/invitations/{token}/redeem', body={})
        diner_cookie = http.cookies.SimpleCookie(redeem['headers']['Set-Cookie'])['settletable_session'].value

        # 1. Diner attempting AssignParticipantQuantity is rejected with 403
        bad_assign = self.client.post('/api/meals/m1/apply', body={
            'kind': 'AssignParticipantQuantity',
            'command_id': 'cmd-bad',
            'participant_id': 'O',
            'item_id': 'item-1',
            'quantity': 1,
            'expected_item_revision': 1,
            'expected_financial_revision': 1,
        }, headers={'HTTP_COOKIE': f'settletable_session={diner_cookie}'})
        self.assertEqual(bad_assign['status'], 403)

        # 2. Organizer assigns quantity 1 to Diner D
        assign_d = self.client.post('/api/meals/m1/apply', body={
            'kind': 'AssignParticipantQuantity',
            'command_id': 'cmd-assign-d',
            'participant_id': 'D',
            'item_id': 'item-1',
            'quantity': 1,
            'expected_item_revision': 1,
            'expected_financial_revision': 1,
        }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(assign_d['status'], 200)
        self.assertEqual(assign_d['json']['changed_claims'][0]['participant_id'], 'D')
        self.assertEqual(assign_d['json']['changed_claims'][0]['assigned_by'], 'O')

        # 3. Check snapshot reflects auditability
        snap = self.client.get('/api/meals/m1/snapshot',
                               headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        claim = snap['json']['claims'][0]
        self.assertEqual(claim['participant_id'], 'D')
        self.assertEqual(claim['assigned_by'], 'O')

    def test_transport_set_item_allocations_and_rejections(self):
        boot = self.client.post('/api/meals/m_alloc/bootstrap', body={
            'participants': [
                {'id': 'O', 'name': 'Organizer', 'organizer': True},
                {'id': 'D1', 'name': 'Diner 1', 'organizer': False},
                {'id': 'D2', 'name': 'Diner 2', 'organizer': False},
            ]
        })
        org_cred = boot['json']['sessions'][0]['credential']

        # Replace receipt with item of quantity 2
        rcpt_cmd = {
            'kind': 'ReplaceReceipt',
            'command_id': 'cmd-rcpt',
            'expected_revision': 0,
            'expected_financial_revision': 0,
            'receipt': {
                'items': [{'id': 'item-1', 'label': 'Noodles', 'quantity': 2, 'line_sen': 1200}],
                'subtotal_sen': 1200,
                'total_sen': 1200,
            }
        }
        self.client.post('/api/meals/m_alloc/apply', body=rcpt_cmd,
                         headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})

        # Diner D1 redeems invitation
        inv = self.client.post('/api/meals/m_alloc/invitations', body={'participant_id': 'D1'},
                               headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        token = inv['json']['token']
        redeem = self.client.post(f'/api/meals/m_alloc/invitations/{token}/redeem', body={})
        diner_cookie = http.cookies.SimpleCookie(redeem['headers']['Set-Cookie'])['settletable_session'].value

        # 1. Diner D1 calling SetItemAllocations is rejected with HTTP 403 forbidden
        bad_diner_alloc = self.client.post('/api/meals/m_alloc/apply', body={
            'kind': 'SetItemAllocations',
            'command_id': 'cmd-diner-forbidden',
            'item_id': 'item-1',
            'allocations': [{'participant_id': 'D1', 'quantity': 1}],
            'expected_item_revision': 1,
            'expected_financial_revision': 1,
        }, headers={'HTTP_COOKIE': f'settletable_session={diner_cookie}'})
        self.assertEqual(bad_diner_alloc['status'], 403)

        # 2. Reject floating-point quantity with HTTP 400
        bad_float = self.client.post('/api/meals/m_alloc/apply', body={
            'kind': 'SetItemAllocations',
            'command_id': 'cmd-float',
            'item_id': 'item-1',
            'allocations': [{'participant_id': 'O', 'quantity': 0.5}],
            'expected_item_revision': 1,
            'expected_financial_revision': 1,
        }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(bad_float['status'], 400)

        # 3. Reject capacity overflow (total 3 > 2) with HTTP 400 (quantity_capacity)
        bad_cap = self.client.post('/api/meals/m_alloc/apply', body={
            'kind': 'SetItemAllocations',
            'command_id': 'cmd-cap',
            'item_id': 'item-1',
            'allocations': [
                {'participant_id': 'O', 'quantity': 2},
                {'participant_id': 'D1', 'quantity': 1},
            ],
            'expected_item_revision': 1,
            'expected_financial_revision': 1,
        }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(bad_cap['status'], 400)
        self.assertEqual(bad_cap['json']['error'], 'quantity_capacity')

        # 4. Reject duplicate participants with HTTP 400 (invalid_input)
        bad_dup = self.client.post('/api/meals/m_alloc/apply', body={
            'kind': 'SetItemAllocations',
            'command_id': 'cmd-dup',
            'item_id': 'item-1',
            'allocations': [
                {'participant_id': 'O', 'quantity': 1},
                {'participant_id': 'O', 'quantity': 1},
            ],
            'expected_item_revision': 1,
            'expected_financial_revision': 1,
        }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(bad_dup['status'], 400)
        self.assertEqual(bad_dup['json']['error'], 'invalid_input')

        # 5. Reject stale item revision with HTTP 409 (item_revision_conflict)
        bad_stale = self.client.post('/api/meals/m_alloc/apply', body={
            'kind': 'SetItemAllocations',
            'command_id': 'cmd-stale',
            'item_id': 'item-1',
            'allocations': [{'participant_id': 'O', 'quantity': 1}],
            'expected_item_revision': 99,
            'expected_financial_revision': 1,
        }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(bad_stale['status'], 409)
        self.assertEqual(bad_stale['json']['error'], 'item_revision_conflict')

        # 6. Valid atomic equal split: 3 diners splitting 2 portions -> 2/3 each
        ok_alloc = self.client.post('/api/meals/m_alloc/apply', body={
            'kind': 'SetItemAllocations',
            'command_id': 'cmd-ok-split',
            'item_id': 'item-1',
            'allocations': [
                {'participant_id': 'O', 'quantity': [2, 3]},
                {'participant_id': 'D1', 'quantity': [2, 3]},
                {'participant_id': 'D2', 'quantity': [2, 3]},
            ],
            'expected_item_revision': 1,
            'expected_financial_revision': 1,
        }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(ok_alloc['status'], 200)
        self.assertEqual(len(ok_alloc['json']['changed_claims']), 3)
        for c in ok_alloc['json']['changed_claims']:
            self.assertEqual(c['item_id'], 'item-1')
            self.assertEqual(c['quantity'], [2, 3])
            self.assertEqual(c['assigned_by'], 'O')

        # 7. Snapshot reflects the 3 claims correctly
        snap = self.client.get('/api/meals/m_alloc/snapshot',
                               headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(len(snap['json']['claims']), 3)

        # 8. Reset/clear all claims with empty allocations list
        clear_alloc = self.client.post('/api/meals/m_alloc/apply', body={
            'kind': 'SetItemAllocations',
            'command_id': 'cmd-clear',
            'item_id': 'item-1',
            'allocations': [],
            'expected_item_revision': 2,
            'expected_financial_revision': 1,
        }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(clear_alloc['status'], 200)
        self.assertEqual(len(clear_alloc['json']['changed_claims']), 0)
        snap_cleared = self.client.get('/api/meals/m_alloc/snapshot',
                                       headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(len(snap_cleared['json']['claims']), 0)

    def test_transport_strict_fraction_and_boolean_rejections(self):
        boot = self.client.post('/api/meals/m_strict/bootstrap', body={
            'participants': [
                {'id': 'O', 'name': 'Organizer', 'organizer': True},
                {'id': 'D', 'name': 'Diner', 'organizer': False},
            ]
        })
        org_cred = boot['json']['sessions'][0]['credential']

        rcpt_cmd = {
            'kind': 'ReplaceReceipt',
            'command_id': 'cmd-rcpt',
            'expected_revision': 0,
            'expected_financial_revision': 0,
            'receipt': {
                'items': [{'id': 'item-1', 'label': 'Noodles', 'quantity': 2, 'line_sen': 1200}],
                'subtotal_sen': 1200,
                'total_sen': 1200,
            }
        }
        self.client.post('/api/meals/m_strict/apply', body=rcpt_cmd,
                         headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})

        # Test SetItemAllocations malformed quantities:
        malformed_cases = [
            True, False, 0, -1, 1.5, "1", None, {},
            [True, 2], [1, False], [True, False],
            [0, 2], [1, 0], [-1, 2], [1, -2],
            ["1", 2], [1, "2"], [1.5, 2], [1, 2.5],
            [], [1], [1, 2, 3]
        ]
        for idx, bad_qty in enumerate(malformed_cases):
            res = self.client.post('/api/meals/m_strict/apply', body={
                'kind': 'SetItemAllocations',
                'command_id': f'cmd-malformed-{idx}',
                'item_id': 'item-1',
                'allocations': [{'participant_id': 'O', 'quantity': bad_qty}],
                'expected_item_revision': 1,
                'expected_financial_revision': 1,
            }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
            self.assertEqual(res['status'], 400, f"Expected 400 for bad quantity {bad_qty!r}, got {res['status']}")
            self.assertIn(res['json']['error'], ('invalid_input', 'invalid_number'))

        # Test SetOwnQuantity malformed quantities:
        bad_own_cases = [
            True, False, 0, -1, 1.5, "1", {},
            [True, 2], [1, False], [0, 2], [1, 0], [-1, 2], [1, -2],
            ["1", 2], [1.5, 2], [], [1], [1, 2, 3]
        ]
        for idx, bad_qty in enumerate(bad_own_cases):
            res = self.client.post('/api/meals/m_strict/apply', body={
                'kind': 'SetOwnQuantity',
                'command_id': f'cmd-own-malformed-{idx}',
                'item_id': 'item-1',
                'quantity': bad_qty,
                'expected_item_revision': 1,
                'expected_financial_revision': 1,
            }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
            self.assertEqual(res['status'], 400, f"Expected 400 for bad SetOwnQuantity {bad_qty!r}")
            self.assertIn(res['json']['error'], ('invalid_input', 'invalid_number'))

        # Test AssignParticipantQuantity malformed quantities:
        for idx, bad_qty in enumerate(bad_own_cases):
            res = self.client.post('/api/meals/m_strict/apply', body={
                'kind': 'AssignParticipantQuantity',
                'command_id': f'cmd-assign-malformed-{idx}',
                'participant_id': 'D',
                'item_id': 'item-1',
                'quantity': bad_qty,
                'expected_item_revision': 1,
                'expected_financial_revision': 1,
            }, headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
            self.assertEqual(res['status'], 400, f"Expected 400 for bad AssignParticipantQuantity {bad_qty!r}")
            self.assertIn(res['json']['error'], ('invalid_input', 'invalid_number'))

        # Test ReplaceReceipt malformed item quantity:
        bad_rcpt_item = {
            'kind': 'ReplaceReceipt',
            'command_id': 'cmd-bad-rcpt-qty',
            'expected_revision': 1,
            'expected_financial_revision': 1,
            'receipt': {
                'items': [{'id': 'item-2', 'label': 'Dish', 'quantity': [True, 2], 'line_sen': 500}],
                'subtotal_sen': 500,
                'total_sen': 500,
            }
        }
        res_rcpt = self.client.post('/api/meals/m_strict/apply', body=bad_rcpt_item,
                                    headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(res_rcpt['status'], 400)
        self.assertEqual(res_rcpt['json']['error'], 'invalid_input')

    def test_static_join_shell_serving(self):
        res = self.client.get('/join/meal-abc')
        self.assertEqual(res['status'], 200)
        self.assertEqual(res['headers']['Content-Type'], 'text/html; charset=utf-8')
        self.assertIn(b'<!DOCTYPE html>', res['body'])

    def test_join_request_endpoints_flow(self):
        boot = self.client.post('/api/meals/m_join/bootstrap', body={
            'participants': [
                {'id': 'O', 'name': 'Host', 'organizer': True},
                {'id': 'D', 'name': 'Guest', 'organizer': False},
            ]
        })
        org_cred = boot['json']['sessions'][0]['credential']

        # 1. Unauthenticated creation: Organizer cannot be joined via diner join request (uniform anti-enumeration 400)
        res_org = self.client.post('/api/meals/m_join/join-requests', body={'display_name': 'Host'})
        self.assertEqual(res_org['status'], 400)
        self.assertEqual(res_org['json']['error'], 'invalid_join_target')

        # 2. Unknown participant returns 400 (uniform anti-enumeration response)
        res_unk = self.client.post('/api/meals/m_join/join-requests', body={'display_name': 'Unknown'})
        self.assertEqual(res_unk['status'], 400)
        self.assertEqual(res_unk['json']['error'], 'invalid_join_target')

        # 3. Valid creation for Guest
        res_guest = self.client.post('/api/meals/m_join/join-requests', body={'display_name': 'Guest'})
        self.assertEqual(res_guest['status'], 201)
        req_id = res_guest['json']['request_id']
        token = res_guest['json']['claim_token']
        self.assertEqual(res_guest['json']['participant_id'], 'D')
        self.assertEqual(res_guest['json']['status'], 'pending')

        # 3b. Duplicate request while pending is rejected (409 active_join_request_exists)
        res_dup = self.client.post('/api/meals/m_join/join-requests', body={'display_name': 'Guest'})
        self.assertEqual(res_dup['status'], 409)
        self.assertEqual(res_dup['json']['error'], 'active_join_request_exists')

        # 4. Inspect request
        inspect_res = self.client.get(f'/api/meals/m_join/join-requests/{req_id}?claim_token={token}')
        self.assertEqual(inspect_res['status'], 200)
        self.assertEqual(inspect_res['json']['status'], 'pending')

        # 5. Organizer lists join requests
        list_res = self.client.get('/api/meals/m_join/join-requests',
                                   headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(list_res['status'], 200)
        self.assertEqual(len(list_res['json']['join_requests']), 1)
        self.assertEqual(list_res['json']['join_requests'][0]['id'], req_id)

        # 6. Organizer approves
        approve_res = self.client.post(f'/api/meals/m_join/join-requests/{req_id}/review',
                                       body={'action': 'approve'},
                                       headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(approve_res['status'], 200)
        self.assertEqual(approve_res['json']['status'], 'approved')

        # 7. Guest claims approved request and receives session cookie
        claim_res = self.client.post(f'/api/meals/m_join/join-requests/{req_id}/claim',
                                     body={'claim_token': token})
        self.assertEqual(claim_res['status'], 200)
        self.assertEqual(claim_res['json']['participant_id'], 'D')
        self.assertEqual(claim_res['json']['status'], 'claimed')
        set_cookie = claim_res['headers'].get('Set-Cookie', '')
        self.assertIn('settletable_session=', set_cookie)
        self.assertIn('HttpOnly', set_cookie)

        # 8. Replay claim fails
        replay_res = self.client.post(f'/api/meals/m_join/join-requests/{req_id}/claim',
                                      body={'claim_token': token})
        self.assertEqual(replay_res['status'], 400)
        self.assertEqual(replay_res['json']['error'], 'invalid_join_request')

    def test_cancel_join_request_endpoint(self):
        # Bootstrap meal
        boot = self.client.post('/api/meals/m_cancel_jr/bootstrap', body={
            'participants': [{'id': 'O', 'name': 'Host', 'organizer': True},
                             {'id': 'D1', 'name': 'Diner1', 'organizer': False},
                             {'id': 'D2', 'name': 'Diner2', 'organizer': False}]
        })
        self.assertEqual(boot['status'], 201)
        org_cred = boot['json']['sessions'][0]['credential']

        # 1. Create join request
        create_res = self.client.post('/api/meals/m_cancel_jr/join-requests', body={'display_name': 'Diner1'})
        self.assertEqual(create_res['status'], 201)
        req_id = create_res['json']['request_id']
        token = create_res['json']['claim_token']

        # 2. Cancel join request with claim token
        cancel_res = self.client.post(f'/api/meals/m_cancel_jr/join-requests/{req_id}/cancel',
                                      body={'claim_token': token})
        self.assertEqual(cancel_res['status'], 200)
        self.assertTrue(cancel_res['json']['ok'])
        self.assertEqual(cancel_res['json']['status'], 'cancelled')

        # 3. Inspect confirms cancelled
        inspect_res = self.client.get(f'/api/meals/m_cancel_jr/join-requests/{req_id}',
                                      headers={'HTTP_X_CLAIM_TOKEN': token})
        self.assertEqual(inspect_res['status'], 200)
        self.assertEqual(inspect_res['json']['status'], 'cancelled')

        # 4. Organizer does not see cancelled request in active list
        list_res = self.client.get('/api/meals/m_cancel_jr/join-requests',
                                   headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(list_res['status'], 200)
        self.assertEqual(len(list_res['json']['join_requests']), 0)

        # 5. Diner1 can re-request immediately
        recreate_res = self.client.post('/api/meals/m_cancel_jr/join-requests', body={'display_name': 'Diner1'})
        self.assertEqual(recreate_res['status'], 201)

        # 6a. Malformed token fails with invalid_token (400)
        bad_token = self.client.post(f'/api/meals/m_cancel_jr/join-requests/{req_id}/cancel',
                                     body={'claim_token': 'short'})
        self.assertEqual(bad_token['status'], 400)
        self.assertEqual(bad_token['json']['error'], 'invalid_token')

        # 6b. Well-formed but non-matching token fails with invalid_join_request (400)
        tampered_token = ('A' if token[0] != 'A' else 'B') + token[1:]
        bad_cancel = self.client.post(f'/api/meals/m_cancel_jr/join-requests/{req_id}/cancel',
                                      body={'claim_token': tampered_token})
        self.assertEqual(bad_cancel['status'], 400)
        self.assertEqual(bad_cancel['json']['error'], 'invalid_join_request')

    def test_organizer_claim_and_recovery_endpoints(self):
        # 1. Bootstrap returns organizer_claim info
        boot_res = self.client.post('/api/meals/m_org_claim/bootstrap', body={
            'participants': [{'id': 'O', 'name': 'Host', 'organizer': True},
                             {'id': 'D', 'name': 'Diner', 'organizer': False}]
        })
        self.assertEqual(boot_res['status'], 201)
        self.assertIn('organizer_claim', boot_res['json'])
        claim_token = boot_res['json']['organizer_claim']['token']
        self.assertIn('/#/claim-organizer/', boot_res['json']['organizer_claim']['claim_url'])
        self.assertIn('Max-Age=', boot_res['headers'].get('Set-Cookie', ''))

        # 2. HTML shell served on /claim-organizer/{token} and /claim/{token}
        html_res = self.client.get(f'/claim-organizer/{claim_token}')
        self.assertEqual(html_res['status'], 200)
        self.assertIn(b'<title>SettleTable', html_res['body'])

        # 3. Unauthenticated inspection (both GET path and clean POST body)
        inspect_res = self.client.get(f'/api/organizer-claims/{claim_token}')
        self.assertEqual(inspect_res['status'], 200)
        self.assertTrue(inspect_res['json']['valid'])
        self.assertEqual(inspect_res['json']['meal_id'], 'm_org_claim')
        self.assertEqual(inspect_res['json']['organizer_name'], 'Host')

        # 3b. Clean POST inspection without token in URL path
        post_inspect = self.client.post('/api/organizer-claims/inspect', body={'claim_token': claim_token})
        self.assertEqual(post_inspect['status'], 200)
        self.assertTrue(post_inspect['json']['valid'])
        self.assertEqual(post_inspect['json']['meal_id'], 'm_org_claim')
        self.assertEqual(post_inspect['json']['organizer_name'], 'Host')

        # 4. Action header protection on claim redemption
        no_action = self.client.request('POST', f'/api/meals/m_org_claim/organizer-claims/{claim_token}/claim',
                                        body={}, headers={'HTTP_X_SETTLETABLE_ACTION': ''})
        self.assertEqual(no_action['status'], 400)
        self.assertEqual(no_action['json']['error'], 'missing_action_header')

        # 5. Successful claim redemption sets HttpOnly session cookie with Max-Age
        redeem_res = self.client.post(f'/api/meals/m_org_claim/organizer-claims/{claim_token}/claim', body={})
        self.assertEqual(redeem_res['status'], 200)
        self.assertEqual(redeem_res['json']['participant_id'], 'O')
        self.assertEqual(redeem_res['json']['status'], 'claimed')
        set_cookie = redeem_res['headers'].get('Set-Cookie', '')
        self.assertIn('settletable_session=', set_cookie)
        self.assertIn('HttpOnly', set_cookie)
        self.assertIn('Max-Age=604800', set_cookie)

        # 6. Replay of consumed claim fails with 409 organizer_claim_consumed
        replay_res = self.client.post(f'/api/meals/m_org_claim/organizer-claims/{claim_token}/claim', body={})
        self.assertEqual(replay_res['status'], 409)
        self.assertEqual(replay_res['json']['error'], 'organizer_claim_consumed')

        # Extract session cookie for subsequent authenticated tests
        cookie_val = set_cookie.split(';')[0].split('=', 1)[1]

        # 7. Authenticated organizer generates an emergency recovery link
        rec_res = self.client.post('/api/meals/m_org_claim/organizer-claims', body={},
                                   headers={'HTTP_COOKIE': f'settletable_session={cookie_val}'})
        self.assertEqual(rec_res['status'], 201)
        self.assertIn('token', rec_res['json'])
        self.assertIn('claim_url', rec_res['json'])
        new_token = rec_res['json']['token']

        # 8. Unauthenticated call to generate recovery link fails with 401
        unauth_res = self.client.post('/api/meals/m_org_claim/organizer-claims', body={})
        self.assertEqual(unauth_res['status'], 401)

        # 9. New recovery link redeems successfully via clean POST body (no token in URL path)
        rec_claim_res = self.client.post('/api/meals/m_org_claim/organizer-claims/claim',
                                         body={'claim_token': new_token})
        self.assertEqual(rec_claim_res['status'], 200)
        self.assertEqual(rec_claim_res['json']['participant_id'], 'O')
        self.assertEqual(rec_claim_res['json']['status'], 'claimed')

    def test_invitation_clean_body_inspection_and_redemption_endpoints(self):
        # 1. Bootstrap meal
        boot_res = self.client.post('/api/meals/m_inv_clean/bootstrap', body={
            'participants': [{'id': 'O', 'name': 'Host', 'organizer': True},
                             {'id': 'D', 'name': 'Diner', 'organizer': False}]
        })
        self.assertEqual(boot_res['status'], 201)
        org_cred = boot_res['json']['sessions'][0]['credential']

        # 2. Issue invitation - returns token and invite_url with fragment format
        inv_res = self.client.post('/api/meals/m_inv_clean/invitations',
                                   body={'participant_id': 'D', 'invite_ttl': 3600},
                                   headers={'HTTP_AUTHORIZATION': f'Bearer {org_cred}'})
        self.assertEqual(inv_res['status'], 201)
        token = inv_res['json']['token']
        self.assertIn('/#/invite/', inv_res['json']['invite_url'])

        # 3. Legacy GET /invite/{token} serves HTML shell
        html_res = self.client.get(f'/invite/{token}')
        self.assertEqual(html_res['status'], 200)
        self.assertIn(b'<title>SettleTable', html_res['body'])

        # 4. Clean POST /api/invitations/inspect with token in JSON body
        inspect_clean = self.client.post('/api/invitations/inspect', body={'invitation_token': token})
        self.assertEqual(inspect_clean['status'], 200)
        self.assertTrue(inspect_clean['json']['valid'])
        self.assertEqual(inspect_clean['json']['meal_id'], 'm_inv_clean')
        self.assertEqual(inspect_clean['json']['participant_name'], 'Diner')

        # 4b. Invalid / non-existent token in POST /api/invitations/inspect returns valid=False
        bad_inspect = self.client.post('/api/invitations/inspect', body={'invitation_token': 'Z' * 43})
        self.assertEqual(bad_inspect['status'], 200)
        self.assertFalse(bad_inspect['json']['valid'])
        self.assertEqual(bad_inspect['json']['reason'], 'not_found')

        # 4c. Missing token in body returns 400
        missing_token = self.client.post('/api/invitations/inspect', body={})
        self.assertEqual(missing_token['status'], 400)
        self.assertEqual(missing_token['json']['error'], 'invalid_invitation')

        # 5. Clean POST /api/meals/{meal_id}/invitations/redeem with token in JSON body
        # 5a. Action header required on mutating redemption
        no_action = self.client.request('POST', '/api/meals/m_inv_clean/invitations/redeem',
                                        body={'invitation_token': token}, headers={'HTTP_X_SETTLETABLE_ACTION': ''})
        self.assertEqual(no_action['status'], 400)
        self.assertEqual(no_action['json']['error'], 'missing_action_header')

        # 5b. Successful clean redemption
        redeem_clean = self.client.post('/api/meals/m_inv_clean/invitations/redeem',
                                        body={'invitation_token': token})
        self.assertEqual(redeem_clean['status'], 200)
        self.assertEqual(redeem_clean['json']['participant_id'], 'D')
        self.assertIn('Set-Cookie', redeem_clean['headers'])
        self.assertIn('settletable_session=', redeem_clean['headers']['Set-Cookie'])
        self.assertIn('HttpOnly', redeem_clean['headers']['Set-Cookie'])

        # 6. Replay attack fails with 400 invalid_invitation
        replay_clean = self.client.post('/api/meals/m_inv_clean/invitations/redeem',
                                        body={'invitation_token': token})
        self.assertEqual(replay_clean['status'], 400)
        self.assertEqual(replay_clean['json']['error'], 'invalid_invitation')

        # 7. Post-redemption inspection reflects consumed state
        inspect_post = self.client.post('/api/invitations/inspect', body={'invitation_token': token})
        self.assertEqual(inspect_post['status'], 200)
        self.assertFalse(inspect_post['json']['valid'])
        self.assertEqual(inspect_post['json']['reason'], 'consumed')

    def test_browser_assets_do_not_contain_url_token_fallbacks(self):
        """Verify static app.js does not fall back to embedding invitation or claim tokens in API URL paths."""
        js_res = self.client.get('/static/app.js')
        self.assertEqual(js_res['status'], 200)
        js_code = js_res['body'].decode('utf-8')

        # Verify no token interpolation into /api/invitations/ or /api/organizer-claims/
        self.assertNotIn('/api/invitations/${', js_code)
        self.assertNotIn('/api/organizer-claims/${', js_code)
        self.assertNotIn('/organizer-claims/${', js_code)
        self.assertNotIn('/invitations/${', js_code)

        # Verify clean body-based inspection and redemption calls are present
        self.assertIn("apiCall('/api/invitations/inspect', 'POST', { invitation_token: token })", js_code)
        self.assertIn("apiCall(`/api/meals/${inspection.meal_id}/invitations/redeem`, 'POST', { invitation_token: token })", js_code)
        self.assertIn("apiCall('/api/organizer-claims/inspect', 'POST', { claim_token: token })", js_code)
        self.assertIn("apiCall(`/api/meals/${inspection.meal_id}/organizer-claims/claim`, 'POST', { claim_token: token })", js_code)



if __name__ == '__main__':
    unittest.main()
