from django.core.management.base import BaseCommand, CommandError

from openfinance.client import PluggyClient, PluggyCredentials, PluggyError


class Command(BaseCommand):
    help = (
        'Mostra estado e contas de cada item Pluggy. Só identificadores e '
        'enums: nenhum saldo, nome ou documento sai daqui.'
    )

    def add_arguments(self, parser):
        parser.add_argument('items', nargs='+', help='Um ou mais item ids.')

    def handle(self, *args, **options):
        try:
            credentials = PluggyCredentials.from_environment()
        except PluggyError as error:
            raise CommandError(str(error)) from None

        client = PluggyClient(credentials)
        total_accounts = 0

        for item_id in options['items']:
            self.stdout.write('')
            try:
                item = client.item(item_id=item_id)
            except PluggyError as error:
                self.stdout.write(f'item={item_id} falhou: {error}')
                continue

            connector = item.get('connector') or {}
            self.stdout.write(
                f'item={item.get("id")} '
                f'status={item.get("status")} '
                f'execution={item.get("executionStatus")} '
                f'connector={connector.get("name")} '
                f'sandbox={connector.get("isSandbox")}'
            )

            try:
                accounts = client.accounts(item_id=item_id)
            except PluggyError as error:
                self.stdout.write(f'  contas falharam: {error}')
                continue

            if not accounts:
                self.stdout.write('  sem contas')
                continue

            for account in accounts:
                total_accounts += 1
                self.stdout.write(
                    f'  account={account.get("id")} '
                    f'type={account.get("type")} '
                    f'subtype={account.get("subtype")} '
                    f'currency={account.get("currencyCode")}'
                )

        self.stdout.write('')
        self.stdout.write(
            f'itens={len(options["items"])} contas={total_accounts}'
        )
