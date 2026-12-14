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
    """Raised when a data request fails.

    Carries the status and, when the API sends one, its own error code and
    message. Those are diagnostics about the request, not the caller's data —
    and without them a bare status number leaves you guessing.
    """

    def __init__(self, message, *, status, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


PROFILE_ENV_VARS = {
    'self': ('PLUGGY_CLIENT_ID', 'PLUGGY_CLIENT_SECRET'),
    'spouse': ('PLUGGY_SPOUSE_CLIENT_ID', 'PLUGGY_SPOUSE_CLIENT_SECRET'),
}


@dataclass(frozen=True)
class PluggyCredentials:
    client_id: str
    client_secret: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL

    @classmethod
    def from_environment(cls, profile='self'):
        env_vars = PROFILE_ENV_VARS.get(profile)
        if env_vars is None:
            raise PluggyAuthError(f'Perfil Pluggy desconhecido: {profile}.')
        id_var, secret_var = env_vars
        client_id = os.environ.get(id_var, '').strip()
        client_secret = os.environ.get(secret_var, '').strip()
        if not client_id or not client_secret:
            raise PluggyAuthError(
                f'{id_var} e {secret_var} precisam estar no '
                'ambiente. Nunca versione esses valores.'
            )
        base_url = os.environ.get('PLUGGY_BASE_URL', '').strip().rstrip('/')
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            base_url=base_url or DEFAULT_BASE_URL,
        )

    @classmethod
    def configured_profiles(cls):
        return [
            profile
            for profile, (id_var, secret_var) in PROFILE_ENV_VARS.items()
            if os.environ.get(id_var, '').strip()
            and os.environ.get(secret_var, '').strip()
        ]


class PluggyClient:
    def __init__(self, credentials, *, clock=timezone.now, opener=None):
        self._credentials = credentials
        self._clock = clock
        self._opener = opener or urllib.request.urlopen
        self._api_key = None
        self._api_key_expires_at = None

    def accounts(self, *, item_id):
        return self._get('/accounts', {'itemId': item_id})['results']

    def credit_card_bills(self, *, account_id):
        return self._get('/bills', {'accountId': account_id}).get('results') or []

    def transactions(self, *, account_id, since=None):
        """Every transaction of one account, following the documented cursor.

        `next` is not a bare token: it is the whole query string of the next
        page, `after` cursor included. Following it verbatim avoids guessing
        at names the API has already rejected twice.
        """
        results = []
        body = self.transactions_page(account_id=account_id)
        for _ in range(MAX_PAGES):
            results.extend(body.get('results') or [])
            query = body.get('next')
            if not query:
                return results
            body = self._get_query('/v2/transactions', query)
        raise PluggyRequestError(
            f'Pluggy devolveu mais de {MAX_PAGES} páginas.', status=0
        )

    def transactions_page(self, *, account_id, after=None):
        """One page of /v2/transactions.

        No `from`: the API answers 400 "property from should not exist". The
        date cutoff is applied where the transactions are read.
        """
        params = {'accountId': account_id}
        if after is not None:
            params['after'] = after
        return self._get('/v2/transactions', params)

    def create_item(self, *, connector_id, parameters=None):
        """Ask Pluggy to open a connection. This has a real side effect."""
        return self._post(
            '/items',
            {'connectorId': connector_id, 'parameters': parameters or {}},
        )

    def connectors(self):
        return self._paged('/connectors', {})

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

    def _post(self, path, payload):
        request = urllib.request.Request(
            f'{self._credentials.base_url}{path}',
            data=json.dumps(payload).encode('utf-8'),
            headers={
                API_KEY_HEADER: self.api_key(),
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            },
            method='POST',
        )
        return self._read(request)

    def _get_query(self, path, query):
        """Follow a query string the API built, without re-encoding it."""
        if not query.startswith('?'):
            query = f'?{query}'
        return self._get_absolute(f'{self._credentials.base_url}{path}{query}')

    def _get_absolute(self, url):
        request = urllib.request.Request(
            url,
            headers={API_KEY_HEADER: self.api_key(), 'Accept': 'application/json'},
            method='GET',
        )
        return self._read(request)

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
            detail = _error_detail(error)
            raise PluggyRequestError(
                f'Pluggy respondeu HTTP {error.code}.{detail["suffix"]}',
                status=error.code,
                code=detail['code'],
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


def _error_detail(error):
    """Read only the API's own code and message out of an error body."""
    try:
        body = json.loads(error.read().decode('utf-8'))
    except Exception:  # noqa: BLE001 - a broken error body must not mask the status
        return {'code': None, 'suffix': ''}
    if not isinstance(body, dict):
        return {'code': None, 'suffix': ''}
    code = body.get('code')
    message = str(body.get('message') or '')[:200]
    parts = [part for part in (f'code={code}' if code else '', message) if part]
    return {'code': code, 'suffix': f' {" ".join(parts)}' if parts else ''}

