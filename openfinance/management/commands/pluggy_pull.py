from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from households.models import Household, HouseholdMembership
from openfinance.client import PluggyClient, PluggyCredentials, PluggyError
from openfinance.ingestion import link_item_accounts, pull_linked_account
from openfinance.models import PluggyItem


class Rollback(Exception):
    """Raised to undo a rehearsal once its numbers have been counted."""


class Command(BaseCommand):
    help = (
        'Vincula conexões Pluggy e traz os lançamentos. Ensaia por padrão: '
        'nada é gravado sem --write.'
    )

    def add_arguments(self, parser):
        parser.add_argument('items', nargs='+', help='Um ou mais item ids.')
        parser.add_argument(
            '--write',
            action='store_true',
            help='Grava de verdade. Sem isto, apenas conta e desfaz.',
        )
        parser.add_argument(
            '--household', type=int, default=None, help='Id do Lar.'
        )
        parser.add_argument(
            '--since',
            default=None,
            help='Só lançamentos desta data em diante, AAAA-MM-DD.',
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

        household, user = self._household(options['household'])
        try:
            since = date.fromisoformat(options['since']) if options['since'] else None
        except ValueError:
            raise CommandError('--since precisa ser AAAA-MM-DD.') from None
        client = PluggyClient(credentials)

        try:
            with transaction.atomic():
                report = self._run(
                    client,
                    household,
                    user,
                    options['items'],
                    since,
                    owner_profile=options['profile'],
                )
                if not options['write']:
                    raise Rollback
        except Rollback:
            pass
        except PluggyError as error:
            raise CommandError(f'Pluggy falhou: {error}') from None

        for line in report:
            self.stdout.write(line)
        self.stdout.write('')
        if options['write']:
            self.stdout.write('Gravado.')
        else:
            self.stdout.write('Ensaio: nada foi gravado. Use --write para valer.')

    def _run(
        self,
        client,
        household,
        user,
        item_ids,
        since=None,
        owner_profile=PluggyItem.PROFILE_SELF,
    ):
        report = []
        total = 0
        for item_id in item_ids:
            links = link_item_accounts(
                household=household,
                user=user,
                client=client,
                item_id=item_id,
                owner_profile=owner_profile,
            )
            report.append(f'item={item_id} contas={len(links)}')
            for link in links:
                if not link.is_tracked:
                    report.append(
                        f'  {link.pluggy_subtype} desligada, nada trazido'
                    )
                    continue
                written = pull_linked_account(
                    link=link, user=user, client=client, since=since
                )
                total += written
                report.append(f'  {link.pluggy_subtype} lançamentos={written}')
        report.append('')
        report.append(f'lançamentos novos={total}')
        return report

    @staticmethod
    def _household(household_id):
        households = Household.objects.filter(is_active=True)
        if household_id is not None:
            households = households.filter(pk=household_id)
        household = households.order_by('pk').first()
        if household is None:
            raise CommandError('Nenhum Lar ativo encontrado.')
        membership = (
            HouseholdMembership.objects.filter(household=household, is_active=True)
            .order_by('pk')
            .first()
        )
        if membership is None:
            raise CommandError(f'Lar {household.pk} sem associação ativa.')
        return household, membership.user
