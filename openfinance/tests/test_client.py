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

    def test_an_error_body_explains_itself_without_leaking_data(self):
        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/v2/transactions'): json_route(
                {'code': 410, 'message': 'This resource is no longer available'},
                status=410,
            ),
        }
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            with self.assertRaises(PluggyRequestError) as raised:
                client.transactions_page(account_id='synthetic-account')

            self.assertEqual(raised.exception.status, 410)
            self.assertEqual(raised.exception.code, 410)
            self.assertIn('no longer available', str(raised.exception))
            self.assertNotIn(SECRET, str(raised.exception))

    def test_reads_the_accounts_of_one_item(self):
        with self._server() as server:
            client = self._client(server)

            accounts = client.accounts(item_id='synthetic-item')

            request = [r for r in server.requests if r.path.startswith('/accounts')][0]
            self.assertIn('itemId=synthetic-item', request.path)
            self.assertEqual(accounts[0]['id'], 'synthetic-account')

    def test_asks_the_v2_endpoint_for_transactions(self):
        """v1 answers 410 and names its replacement; this follows what it said."""
        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/v2/transactions'): json_route(
                {'results': [{'id': 'synthetic-transaction'}]}
            ),
        }
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            body = client.transactions_page(account_id='synthetic-account')

            request = [
                r for r in server.requests if r.path.startswith('/v2/transactions')
            ][0]
            self.assertIn('accountId=synthetic-account', request.path)
            self.assertEqual(body['results'][0]['id'], 'synthetic-transaction')

    def test_passes_the_after_cursor_the_api_accepts(self):
        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/v2/transactions'): json_route({'results': []}),
        }
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            client.transactions_page(
                account_id='synthetic-account', after='synthetic-after'
            )

            request = [
                r for r in server.requests if r.path.startswith('/v2/transactions')
            ][0]
            self.assertIn('after=synthetic-after', request.path)
            self.assertNotIn('cursor=', request.path)

    def test_follows_the_query_string_the_api_hands_back(self):
        """`next` is the whole query string of the next page, not a bare token."""

        def paged(server, request):
            if 'after=' in request.path:
                return {'results': [{'id': 'tx-2'}], 'next': None}, 200
            return (
                {
                    'results': [{'id': 'tx-1'}],
                    'next': '?accountId=synthetic-account&after=opaque%3D%3D',
                },
                200,
            )

        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/v2/transactions'): paged,
        }
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            found = client.transactions(account_id='synthetic-account')

            followed = [
                r for r in server.requests if 'after=' in r.path
            ][0]
            self.assertEqual([item['id'] for item in found], ['tx-1', 'tx-2'])
            self.assertIn('after=opaque%3D%3D', followed.path)

    def test_never_sends_a_from_parameter_the_api_rejects(self):
        """/v2/transactions answers 400 "property from should not exist"."""
        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/v2/transactions'): json_route({'results': []}),
        }
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            client.transactions_page(account_id='synthetic-account')

            request = [
                r for r in server.requests if r.path.startswith('/v2/transactions')
            ][0]
            self.assertNotIn('from=', request.path)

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

    def test_opens_a_connection_and_returns_the_item(self):
        """Envelope modelled on a real POST /items response, not on a guess."""
        observed = {
            'id': 'synthetic-item-id',
            'status': 'UPDATING',
            'executionStatus': 'CREATED',
            'parameter': None,
            'userAction': None,
            'oauthRedirectUri': None,
            'error': None,
            'connector': {'id': 200, 'name': 'MeuPluggy', 'oauth': True},
            'products': ['ACCOUNTS', 'TRANSACTIONS'],
        }
        captured = {}

        def create(server, request):
            captured['body'] = server.requests[-1].body
            return observed, 200

        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('POST', '/items'): create,
        }
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            item = client.create_item(connector_id=200)

            self.assertEqual(item['id'], 'synthetic-item-id')
            self.assertEqual(json.loads(captured['body'])['connectorId'], 200)

    def test_creating_an_item_carries_the_key_and_not_the_secret(self):
        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('POST', '/items'): json_route({'id': 'synthetic-item-id'}),
        }
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            client.create_item(connector_id=200)

            created = [r for r in server.requests if r.path == '/items'][0]
            self.assertEqual(created.headers[API_KEY_HEADER], 'synthetic-api-key-1')
            self.assertNotIn(SECRET, created.body)

    def test_lists_connectors(self):
        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/connectors'): json_route(
                {'results': [{'id': 200, 'name': 'Meu Pluggy'}], 'page': 1,
                 'totalPages': 1}
            ),
        }
        with FakePluggyServer(routes) as server:
            client = self._client(server)

            found = client.connectors()

            self.assertEqual(found[0]['id'], 200)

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
