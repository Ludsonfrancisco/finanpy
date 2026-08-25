import json
from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone

from django.test import SimpleTestCase

from openfinance.client import (
    API_KEY_HEADER,
    PluggyAuthError,
    PluggyClient,
    PluggyCredentials,
    PluggyRequestError,
)
from openfinance.tests.support import FakePluggyServer, json_route

SECRET = 'synthetic-client-secret'


class FrozenClock:
    def __init__(self):
        self.now = datetime(2026, 8, 24, 12, 0, tzinfo=datetime_timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


class PluggyClientTest(SimpleTestCase):
    def setUp(self):
        self.clock = FrozenClock()
        self.issued = []

    def test_authenticates_once_and_reuses_the_key(self):
        with self._server() as server:
            client = self._client(server)

            client.accounts(item_id='synthetic-item')
            client.accounts(item_id='synthetic-item')

            auths = [r for r in server.requests if r.path == '/auth']
            self.assertEqual(len(auths), 1)

    def test_sends_the_key_on_every_data_request(self):
        with self._server() as server:
            client = self._client(server)

            client.accounts(item_id='synthetic-item')

            data = [r for r in server.requests if r.path.startswith('/accounts')]
            self.assertEqual(data[0].headers[API_KEY_HEADER], 'synthetic-api-key-1')

    def test_renews_the_key_before_it_expires(self):
        with self._server() as server:
            client = self._client(server)
            client.accounts(item_id='synthetic-item')

            self.clock.advance(minutes=118)
            client.accounts(item_id='synthetic-item')

            auths = [r for r in server.requests if r.path == '/auth']
            data = [r for r in server.requests if r.path.startswith('/accounts')]
            self.assertEqual(len(auths), 2)
            self.assertEqual(data[-1].headers[API_KEY_HEADER], 'synthetic-api-key-2')

    def test_sends_the_credentials_only_to_the_auth_endpoint(self):
        with self._server() as server:
            client = self._client(server)

            client.accounts(item_id='synthetic-item')

            for request in server.requests:
                if request.path == '/auth':
                    self.assertIn(SECRET, request.body)
                    continue
                self.assertNotIn(SECRET, request.body)
                self.assertNotIn(SECRET, json.dumps(request.headers))

    def test_a_refused_credential_never_reaches_the_error_message(self):
        routes = {('POST', '/auth'): json_route({'message': 'invalid'}, status=403)}
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            with self.assertRaises(PluggyAuthError) as raised:
                client.accounts(item_id='synthetic-item')

            message = str(raised.exception)
            self.assertNotIn(SECRET, message)
            self.assertNotIn('synthetic-client-id', message)
            self.assertIn('403', message)

    def test_a_failing_data_request_keeps_its_status(self):
        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/accounts'): json_route({'message': 'boom'}, status=500),
        }
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            with self.assertRaises(PluggyRequestError) as raised:
                client.accounts(item_id='synthetic-item')

            self.assertEqual(raised.exception.status, 500)

    def test_reads_the_accounts_of_one_item(self):
        with self._server() as server:
            client = self._client(server)

            accounts = client.accounts(item_id='synthetic-item')

            request = [r for r in server.requests if r.path.startswith('/accounts')][0]
            self.assertIn('itemId=synthetic-item', request.path)
            self.assertEqual(accounts[0]['id'], 'synthetic-account')

    def test_reads_the_transactions_of_one_account(self):
        with self._server() as server:
            client = self._client(server)

            found = client.transactions(account_id='synthetic-account')

            request = [
                r for r in server.requests if r.path.startswith('/transactions')
            ][0]
            self.assertIn('accountId=synthetic-account', request.path)
            self.assertEqual(found[0]['id'], 'synthetic-transaction')

    def test_follows_every_page_of_transactions(self):
        def paged(server, request):
            page = 2 if 'page=2' in request.path else 1
            if page == 1:
                return {
                    'results': [{'id': 'synthetic-transaction-1'}],
                    'page': 1,
                    'totalPages': 2,
                }, 200
            return {
                'results': [{'id': 'synthetic-transaction-2'}],
                'page': 2,
                'totalPages': 2,
            }, 200

        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/transactions'): paged,
        }
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            found = client.transactions(account_id='synthetic-account')

            self.assertEqual(
                [item['id'] for item in found],
                ['synthetic-transaction-1', 'synthetic-transaction-2'],
            )

    def test_credentials_come_from_the_environment_and_never_from_code(self):
        with self.settings():
            import os

            os.environ['PLUGGY_CLIENT_ID'] = 'synthetic-client-id'
            os.environ['PLUGGY_CLIENT_SECRET'] = SECRET
            try:
                credentials = PluggyCredentials.from_environment()
            finally:
                del os.environ['PLUGGY_CLIENT_ID']
                del os.environ['PLUGGY_CLIENT_SECRET']

        self.assertEqual(credentials.client_id, 'synthetic-client-id')
        self.assertEqual(credentials.base_url, 'https://api.pluggy.ai')

    def test_a_missing_credential_is_refused_before_any_request(self):
        import os

        os.environ.pop('PLUGGY_CLIENT_ID', None)
        os.environ.pop('PLUGGY_CLIENT_SECRET', None)

        with self.assertRaises(PluggyAuthError):
            PluggyCredentials.from_environment()

    def test_the_repr_of_credentials_hides_the_secret(self):
        credentials = PluggyCredentials(
            client_id='synthetic-client-id', client_secret=SECRET
        )

        self.assertNotIn(SECRET, repr(credentials))

    def _server(self):
        def auth(server, request):
            self.issued.append(1)
            return {'apiKey': f'synthetic-api-key-{len(self.issued)}'}, 200

        routes = {
            ('POST', '/auth'): auth,
            ('GET', '/accounts'): json_route(
                {'results': [{'id': 'synthetic-account'}]}
            ),
            ('GET', '/transactions'): json_route(
                {'results': [{'id': 'synthetic-transaction'}], 'page': 1,
                 'totalPages': 1}
            ),
        }
        return FakePluggyServer(routes)

    def _client(self, server):
        return PluggyClient(
            PluggyCredentials(
                client_id='synthetic-client-id',
                client_secret=SECRET,
                base_url=server.base_url,
            ),
            clock=self.clock,
        )
