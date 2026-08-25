"""HTTP client for the Pluggy API.

Built on the standard library on purpose: speaking JSON to one API is not worth
a new dependency in a project that moves money.

The client secret exists in exactly two places — the environment and the body
of the request to /auth. It never reaches a header, a query string, a log line
or an exception message, because those are the places secrets leak from.
"""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import timedelta

from django.utils import timezone

DEFAULT_BASE_URL = 'https://api.pluggy.ai'
API_KEY_HEADER = 'X-API-KEY'
API_KEY_LIFETIME = timedelta(hours=2)
# Renew before the key actually dies, so a long pull never breaks mid-page.
API_KEY_MARGIN = timedelta(minutes=5)
REQUEST_TIMEOUT_SECONDS = 30
MAX_PAGES = 200


class PluggyError(Exception):
    """Raised when the Pluggy API cannot be used safely."""


class PluggyAuthError(PluggyError):
    """Raised when credentials are missing or refused."""


class PluggyRequestError(PluggyError):
    """Raised when a data request fails. Carries status, never a payload."""

    def __init__(self, message, *, status):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class PluggyCredentials:
    client_id: str
    client_secret: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL

    @classmethod
    def from_environment(cls):
        client_id = os.environ.get('PLUGGY_CLIENT_ID', '').strip()
        client_secret = os.environ.get('PLUGGY_CLIENT_SECRET', '').strip()
        if not client_id or not client_secret:
            raise PluggyAuthError(
                'PLUGGY_CLIENT_ID e PLUGGY_CLIENT_SECRET precisam estar no '
                'ambiente. Nunca versione esses valores.'
            )
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            base_url=os.environ.get('PLUGGY_BASE_URL', DEFAULT_BASE_URL).rstrip('/'),
        )


class PluggyClient:
    def __init__(self, credentials, *, clock=timezone.now, opener=None):
        self._credentials = credentials
        self._clock = clock
        self._opener = opener or urllib.request.urlopen
        self._api_key = None
        self._api_key_expires_at = None

    def accounts(self, *, item_id):
        return self._get('/accounts', {'itemId': item_id})['results']

    def transactions(self, *, account_id, since=None):
        params = {'accountId': account_id}
        if since is not None:
            params['from'] = since.isoformat()
        return self._paged('/transactions', params)

    def item(self, *, item_id):
        return self._get(f'/items/{urllib.parse.quote(item_id)}', None)

    def api_key(self):
        now = self._clock()
        if (
            self._api_key is not None
            and self._api_key_expires_at is not None
            and now + API_KEY_MARGIN < self._api_key_expires_at
        ):
            return self._api_key

        payload = json.dumps(
            {
                'clientId': self._credentials.client_id,
                'clientSecret': self._credentials.client_secret,
            }
        ).encode('utf-8')
        request = urllib.request.Request(
            f'{self._credentials.base_url}/auth',
            data=payload,
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        try:
            body = self._read(request)
        except PluggyRequestError as error:
            raise PluggyAuthError(
                f'Pluggy recusou as credenciais (HTTP {error.status}).'
            ) from None

        key = body.get('apiKey')
        if not key:
            raise PluggyAuthError('Pluggy não devolveu uma API Key.')
        self._api_key = key
        self._api_key_expires_at = now + API_KEY_LIFETIME
        return key

    def _paged(self, path, params):
        results = []
        page = 1
        while page <= MAX_PAGES:
            body = self._get(path, {**params, 'page': page})
            results.extend(body.get('results', []))
            total = body.get('totalPages') or 1
            if page >= total:
                return results
            page += 1
        raise PluggyRequestError(
            f'Pluggy devolveu mais de {MAX_PAGES} páginas.', status=0
        )

    def _get(self, path, params):
        url = f'{self._credentials.base_url}{path}'
        if params:
            url = f'{url}?{urllib.parse.urlencode(params)}'
        request = urllib.request.Request(
            url,
            headers={API_KEY_HEADER: self.api_key(), 'Accept': 'application/json'},
            method='GET',
        )
        return self._read(request)

    def _read(self, request):
        try:
            with self._opener(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raise PluggyRequestError(
                f'Pluggy respondeu HTTP {error.code}.', status=error.code
            ) from None
        except urllib.error.URLError as error:
            raise PluggyError(
                f'Pluggy inacessível: {error.reason}.'
            ) from None

        try:
            return json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            raise PluggyRequestError(
                'Pluggy devolveu um corpo que não é JSON.', status=0
            ) from None
