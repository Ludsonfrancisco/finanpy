from django.core.management.base import BaseCommand, CommandError

from openfinance.client import PluggyClient, PluggyCredentials, PluggyError
from openfinance.shape import describe


class Command(BaseCommand):
    help = (
        'Confere as credenciais Pluggy e descreve a FORMA das respostas. '
        'Nomes de campo e tipos, nunca valores — a saída é segura de colar.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--item', help='Item id para inspecionar contas.')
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

        if options['item']:
            self._section('GET /items/:id', lambda: client.item(item_id=options['item']))
            self._section(
                'GET /accounts?itemId=',
                lambda: {'results': client.accounts(item_id=options['item'])},
            )

        if options['account']:
            self._section(
                'GET /transactions?accountId=',
                lambda: {
                    'results': client.transactions(account_id=options['account'])
                },
            )

        if not options['item'] and not options['account']:
            self.stdout.write(
                'Passe --item para ver contas e --account para ver transações.'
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
