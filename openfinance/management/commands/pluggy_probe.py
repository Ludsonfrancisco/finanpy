from django.core.management.base import BaseCommand, CommandError

from openfinance.client import PluggyClient, PluggyCredentials, PluggyError
from openfinance.shape import collect_urls, describe


class Command(BaseCommand):
    help = (
        'Confere as credenciais Pluggy e descreve a FORMA das respostas. '
        'Nomes de campo e tipos, nunca valores — a saída é segura de colar.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--item', help='Item id para inspecionar contas.')
        parser.add_argument(
            '--connector',
            type=int,
            help='Descreve o que um conector exige para criar um item.',
        )
        parser.add_argument(
            '--discover',
            action='store_true',
            help='Lista os items visíveis e os conectores disponíveis.',
        )
        parser.add_argument(
            '--account', help='Account id para inspecionar transações.'
        )

    def handle(self, *args, **options):
        try:
            credentials = PluggyCredentials.from_environment()
        except PluggyError as error:
            raise CommandError(str(error)) from None

        client = PluggyClient(credentials)
        try:
            client.api_key()
        except PluggyError as error:
            raise CommandError(f'Autenticação falhou: {error}') from None
        self.stdout.write('auth: ok (API Key obtida)')

        if options['discover']:
            self._connectors(client)

        if options['connector']:
            self._connector_schema(client, options['connector'])

        if options['item']:
            self._item_state(client, options['item'])
            self._account_handles(client, options['item'])
            self._section(
                'GET /accounts?itemId= (forma)',
                lambda: {'results': client.accounts(item_id=options['item'])},
            )

        if options['account']:
            page = None
            try:
                page = client.transactions_page(account_id=options['account'])
            except PluggyError as error:
                self.stdout.write(f'transações falharam: {error}')
            if page is not None:
                self._amount_scale(page)
                self._section(
                    'GET /v2/transactions?accountId= (primeira página)',
                    lambda: page,
                )

        if not any(
            (
                options['discover'],
                options['connector'],
                options['item'],
                options['account'],
            )
        ):
            self.stdout.write(
                'Use --discover para achar o item id, depois --item e --account.'
            )

    def _section(self, title, call):
        self.stdout.write('')
        self.stdout.write(f'--- {title} ---')
        try:
            payload = call()
        except PluggyError as error:
            self.stdout.write(f'falhou: {error}')
            return
        for line in describe(payload):
            self.stdout.write(line)

    def _connectors(self, client):
        self.stdout.write('')
        self.stdout.write('--- conectores com "pluggy" no nome ---')
        try:
            found = client.connectors()
        except PluggyError as error:
            self.stdout.write(f'falhou: {error}')
            return
        for entry in found:
            name = str(entry.get('name') or '')
            if 'pluggy' in name.lower():
                self.stdout.write(f'connector={entry.get("id")} nome={name}')

    def _connector_schema(self, client, connector_id):
        """Connector metadata is the same for everyone: public, not personal."""
        self.stdout.write('')
        self.stdout.write(f'--- conector {connector_id} ---')
        try:
            found = client.connectors()
        except PluggyError as error:
            self.stdout.write(f'falhou: {error}')
            return
        entry = next(
            (item for item in found if item.get('id') == connector_id), None
        )
        if entry is None:
            self.stdout.write('conector não disponível para estas credenciais.')
            return
        for key in ('id', 'name', 'type', 'country', 'oauth', 'isOpenFinance'):
            if key in entry:
                self.stdout.write(f'{key}={entry[key]}')
        self.stdout.write('credenciais exigidas:')
        for credential in entry.get('credentials') or []:
            parts = [
                f'{field}={credential.get(field)}'
                for field in ('name', 'label', 'type', 'optional')
                if field in credential
            ]
            self.stdout.write('  ' + ' '.join(parts))
        if not entry.get('credentials'):
            self.stdout.write('  nenhuma')

    def _item_state(self, client, item_id):
        """Status is an enum, not money: seeing it is how you know to wait."""
        self.stdout.write('')
        self.stdout.write('--- estado do item ---')
        try:
            item = client.item(item_id=item_id)
        except PluggyError as error:
            self.stdout.write(f'falhou: {error}')
            return
        for key in ('id', 'status', 'executionStatus', 'lastUpdatedAt'):
            self.stdout.write(f'{key}={item.get(key)}')
        error = item.get('error') or {}
        if error:
            self.stdout.write(f'error.code={error.get("code")}')
        action = item.get('userAction') or {}
        if action:
            self.stdout.write(f'userAction={list(action)}')
        parameter = item.get('parameter') or {}
        if parameter:
            self.stdout.write(f'parameter.campos={list(parameter)}')
        connector = item.get('connector') or {}
        self.stdout.write(f'connector.name={connector.get("name")}')
        self.stdout.write(f'connector.isSandbox={connector.get("isSandbox")}')
        # Only an item that is actually blocked needs a link, and an icon
        # is not an authorisation page.
        if item.get('status') != 'WAITING_USER_INPUT':
            return
        links = sorted(
            link
            for link in collect_urls(item)
            if not link.lower().endswith(
                ('.svg', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico')
            )
        )
        if links:
            self.stdout.write('')
            self.stdout.write('Abra para autorizar (só seu, não compartilhe):')
            for link in links:
                self.stdout.write(f'  {link}')
        else:
            self.stdout.write('nenhum link de autorização na resposta.')

    def _account_handles(self, client, item_id):
        """Ids and enums only — the balance stays on this machine."""
        self.stdout.write('')
        self.stdout.write('--- contas do item ---')
        try:
            accounts = client.accounts(item_id=item_id)
        except PluggyError as error:
            self.stdout.write(f'falhou: {error}')
            return
        if not accounts:
            self.stdout.write('nenhuma conta ainda. Se o status for UPDATING, espere.')
            return
        for account in accounts:
            self.stdout.write(
                f'account={account.get("id")} '
                f'type={account.get("type")} '
                f'subtype={account.get("subtype")} '
                f'currency={account.get("currencyCode")}'
            )

    def _amount_scale(self, page):
        """Reais or cents? Counting decimal places answers it, showing no value.

        The shape report names the type of the first item only, so a single
        round amount would read as an integer and a hundredfold error would
        follow it all the way into the ledger.
        """
        places = {}
        for entry in page.get('results') or []:
            amount = entry.get('amount')
            if amount is None:
                continue
            text = f'{amount}'
            digits = len(text.split('.')[1]) if '.' in text else 0
            places[digits] = places.get(digits, 0) + 1
        self.stdout.write('')
        self.stdout.write('--- escala dos valores (sem valores) ---')
        self.stdout.write(f'casas decimais observadas: {dict(sorted(places.items()))}')
        cursor = page.get('next')
        self.stdout.write(f'next_presente={bool(cursor)} next_url={bool(cursor) and str(cursor).startswith("http")}')

