from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from openfinance.client import PluggyClient, PluggyCredentials, PluggyError
from openfinance.models import PluggyItem
from openfinance.shape import collect_urls, describe

MEU_PLUGGY_CONNECTOR = 200


class Command(BaseCommand):
    help = (
        'Cria uma conexão Pluggy e mostra o item id. Tem efeito real na sua '
        'conta Pluggy: abre uma conexão que pode ser removida no dashboard.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--connector',
            type=int,
            default=MEU_PLUGGY_CONNECTOR,
            help=f'Id do conector. Padrão {MEU_PLUGGY_CONNECTOR} (MeuPluggy).',
        )
        parser.add_argument(
            '--out',
            default='pluggy-link.txt',
            help='Arquivo onde gravar o item id e o link. Vazio desliga.',
        )
        parser.add_argument(
            '--profile',
            choices=[PluggyItem.PROFILE_SELF, PluggyItem.PROFILE_SPOUSE],
            default=PluggyItem.PROFILE_SELF,
            help='Perfil Pluggy (self ou spouse). Padrão: self.',
        )

    def handle(self, *args, **options):
        try:
            credentials = PluggyCredentials.from_environment(
                profile=options['profile']
            )
        except PluggyError as error:
            raise CommandError(str(error)) from None

        client = PluggyClient(credentials)
        try:
            item = client.create_item(connector_id=options['connector'])
        except PluggyError as error:
            raise CommandError(f'Pluggy recusou criar o item: {error}') from None

        # Shape first, answer last: a long dump printed above the item id is how
        # the id scrolls off the screen and the connection has to be redone.
        self.stdout.write('--- forma da resposta (sem valores) ---')
        for line in describe(item):
            self.stdout.write(line)

        report = [
            f'item={item.get("id")}',
            f'status={item.get("status")}',
            f'executionStatus={item.get("executionStatus")}',
        ]
        links = sorted(collect_urls(item))
        if links:
            report.append('')
            report.append('Abra este link no navegador para autorizar:')
            report.extend(f'  {link}' for link in links)
            report.append('Ele é só seu e carrega um token — não compartilhe.')

        self.stdout.write('')
        self.stdout.write('=' * 60)
        for line in report:
            self.stdout.write(line)
        self.stdout.write('=' * 60)

        destination = options['out']
        if destination:
            Path(destination).write_text(
                '\n'.join(report) + '\n', encoding='utf-8'
            )
            self.stdout.write('')
            self.stdout.write(f'Também gravado em {destination}.')
            self.stdout.write(
                'Apague o arquivo depois de autorizar: ele carrega o token.'
            )
