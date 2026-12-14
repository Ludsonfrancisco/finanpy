import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SERVER_SCRIPT = Path(__file__).resolve().parent / 'server.py'
EXPECTED_TOKEN = 'synthetic-test-token-1'


class MockPlannerHandler(BaseHTTPRequestHandler):
    recorded_requests = []

    def log_message(self, format, *args):
        # Silence default stderr access logs during unit tests
        return

    def _send_json(self, status_code: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self) -> bool:
        auth = self.headers.get('Authorization', '')
        if auth != f'Bearer {EXPECTED_TOKEN}':
            self._send_json(401, {'error': 'Não autorizado.'})
            return False
        return True

    def do_GET(self):
        if not self._check_auth():
            return
        parsed = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        self.__class__.recorded_requests.append(
            {'method': 'GET', 'path': parsed.path, 'query': query}
        )
        if parsed.path == '/api/planner/summary/':
            self._send_json(
                200,
                {
                    'month': query.get('mes', '2026-04'),
                    'income_total': '10000.00',
                    'expenses_total': '1800.00',
                    'surplus': '8200.00',
                },
            )
            return
        self._send_json(404, {'error': 'Não encontrado.'})

    def do_POST(self):
        if not self._check_auth():
            return
        length = int(self.headers.get('Content-Length') or '0')
        raw_body = self.rfile.read(length).decode('utf-8') if length else '{}'
        body = json.loads(raw_body)
        parsed = urlparse(self.path)
        self.__class__.recorded_requests.append(
            {'method': 'POST', 'path': parsed.path, 'body': body}
        )
        if parsed.path == '/api/planner/items/':
            self._send_json(
                201,
                {
                    'deduplicated': False,
                    'item': {
                        'id': 42,
                        'name': body.get('name'),
                        'default_amount': body.get('default_amount', '0.00'),
                    },
                },
            )
            return
        if parsed.path == '/api/planner/entries/42/2026-04/paid/':
            self._send_json(
                200,
                {
                    'item_id': 42,
                    'month': '2026-04',
                    'is_paid': body.get('is_paid'),
                },
            )
            return
        if parsed.path == '/api/planner/entries/42/2026-04/amount/':
            self._send_json(
                200,
                {
                    'item_id': 42,
                    'month': '2026-04',
                    'amount': body.get('amount'),
                },
            )
            return
        self._send_json(404, {'error': 'Não encontrado.'})


class McpServerEndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = HTTPServer(('127.0.0.1', 0), MockPlannerHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        MockPlannerHandler.recorded_requests.clear()

    def _run_session(
        self,
        messages: list[dict],
        *,
        env_overrides: dict[str, str | None],
    ):
        env = os.environ.copy()
        for key, value in env_overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value

        stdin_payload = '\n'.join(json.dumps(m) for m in messages) + '\n'
        proc = subprocess.run(
            [sys.executable, str(SERVER_SCRIPT)],
            input=stdin_payload,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        return [json.loads(line) for line in lines]

    def test_initialize_tools_list_and_tool_calls(self):
        messages = [
            {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'initialize',
                'params': {'protocolVersion': '2024-11-05'},
            },
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'ping'},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'},
            {
                'jsonrpc': '2.0',
                'id': 4,
                'method': 'tools/call',
                'params': {
                    'name': 'lar_month_summary',
                    'arguments': {'mes': '2026-04', 'owner': 'all'},
                },
            },
            {
                'jsonrpc': '2.0',
                'id': 5,
                'method': 'tools/call',
                'params': {
                    'name': 'lar_create_item',
                    'arguments': {
                        'name': 'Cartão Inter',
                        'direction': 'expense',
                        'debt_type': 'card',
                        'default_amount': '850.00',
                    },
                },
            },
            {
                'jsonrpc': '2.0',
                'id': 6,
                'method': 'tools/call',
                'params': {
                    'name': 'lar_mark_paid',
                    'arguments': {
                        'item_id': 42,
                        'month': '2026-04',
                        'is_paid': True,
                    },
                },
            },
            {
                'jsonrpc': '2.0',
                'id': 7,
                'method': 'tools/call',
                'params': {
                    'name': 'lar_update_amount',
                    'arguments': {
                        'item_id': 42,
                        'month': '2026-04',
                        'amount': '650.00',
                    },
                },
            },
        ]

        responses = self._run_session(
            messages,
            env_overrides={
                'LAR_FINANCE_URL': f'http://127.0.0.1:{self.port}',
                'LAR_FINANCE_API_TOKEN': EXPECTED_TOKEN,
            },
        )
        # 7 responses because notifications/initialized must not emit a response
        self.assertEqual(len(responses), 7)
        by_id = {resp['id']: resp for resp in responses}

        # initialize
        init_res = by_id[1]['result']
        self.assertEqual(init_res['protocolVersion'], '2024-11-05')
        self.assertEqual(init_res['capabilities'], {'tools': {}})
        self.assertEqual(init_res['serverInfo']['name'], 'lar-finance-mcp')

        # ping
        self.assertEqual(by_id[2]['result'], {})

        # tools/list
        tool_names = [t['name'] for t in by_id[3]['result']['tools']]
        self.assertEqual(
            tool_names,
            [
                'lar_month_summary',
                'lar_list_items',
                'lar_get_item',
                'lar_projection',
                'lar_cards_and_debts',
                'lar_create_item',
                'lar_mark_paid',
                'lar_update_amount',
            ],
        )

        # lar_month_summary
        summary_res = by_id[4]['result']
        self.assertFalse(summary_res['isError'])
        summary_payload = json.loads(summary_res['content'][0]['text'])
        self.assertEqual(summary_payload['month'], '2026-04')
        self.assertEqual(summary_payload['surplus'], '8200.00')

        # lar_create_item
        create_res = by_id[5]['result']
        self.assertFalse(create_res['isError'])
        create_payload = json.loads(create_res['content'][0]['text'])
        self.assertFalse(create_payload['deduplicated'])
        self.assertEqual(create_payload['item']['id'], 42)

        # lar_mark_paid
        paid_res = by_id[6]['result']
        self.assertFalse(paid_res['isError'])
        paid_payload = json.loads(paid_res['content'][0]['text'])
        self.assertTrue(paid_payload['is_paid'])

        # lar_update_amount
        amount_res = by_id[7]['result']
        self.assertFalse(amount_res['isError'])
        amount_payload = json.loads(amount_res['content'][0]['text'])
        self.assertEqual(amount_payload['amount'], '650.00')

        self.assertEqual(len(MockPlannerHandler.recorded_requests), 4)

    def test_missing_api_token_returns_error_without_http_call(self):
        responses = self._run_session(
            [
                {
                    'jsonrpc': '2.0',
                    'id': 10,
                    'method': 'tools/call',
                    'params': {
                        'name': 'lar_month_summary',
                        'arguments': {'mes': '2026-04'},
                    },
                },
            ],
            env_overrides={
                'LAR_FINANCE_URL': f'http://127.0.0.1:{self.port}',
                'LAR_FINANCE_API_TOKEN': None,
            },
        )
        self.assertEqual(len(responses), 1)
        result = responses[0]['result']
        self.assertTrue(result['isError'])
        payload = json.loads(result['content'][0]['text'])
        self.assertIn('LAR_FINANCE_API_TOKEN', payload['error'])
        self.assertEqual(MockPlannerHandler.recorded_requests, [])

    def test_http_error_from_backend_surfaces_as_tool_error(self):
        responses = self._run_session(
            [
                {
                    'jsonrpc': '2.0',
                    'id': 11,
                    'method': 'tools/call',
                    'params': {
                        'name': 'lar_get_item',
                        'arguments': {'item_id': 999},
                    },
                },
            ],
            env_overrides={
                'LAR_FINANCE_URL': f'http://127.0.0.1:{self.port}',
                'LAR_FINANCE_API_TOKEN': EXPECTED_TOKEN,
            },
        )
        self.assertEqual(len(responses), 1)
        result = responses[0]['result']
        self.assertTrue(result['isError'])
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual(payload['status'], 404)


if __name__ == '__main__':
    unittest.main()
