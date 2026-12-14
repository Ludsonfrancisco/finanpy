from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from households.models import Household, HouseholdMembership
from openfinance.card_sync import (
    sync_household_cards,
    sync_item_cards_to_planner,
)
from openfinance.client import PluggyClient, PluggyCredentials, PluggyError
from openfinance.models import PluggyItem


class Rollback(Exception):
    """Raised to undo a rehearsal once its numbers have been counted."""


class Command(BaseCommand):
    help = (
        'Sincroniza cartões de crédito Pluggy no plano mensal do Lar. '
        'Ensaia por padrão: nada é gravado sem --write.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--profile',
            choices=[PluggyItem.PROFILE_SELF, PluggyItem.PROFILE_SPOUSE, 'all'],
            default='all',
            help='Perfil Pluggy (self, spouse ou all). Padrão: all.',
        )
        parser.add_argument(
            '--item',
            default=None,
            help='Id de um item Pluggy específico para sincronizar.',
        )
        parser.add_argument(
            '--household',
            type=int,
            default=None,
            help='Id do Lar.',
        )
        parser.add_argument(
            '--month',
            default=None,
            help='Mês de referência no formato AAAA-MM (ou AAAA-MM-DD).',
        )
        parser.add_argument(
            '--write',
            action='store_true',
            help='Grava de verdade. Sem isto, apenas conta e desfaz.',
        )

    def handle(self, *args, **options):
        household, user = self._household(options['household'])
        reference_month = self._parse_month(options['month'])
        profile = options['profile']
        item_id = options['item']

        summary = None
        try:
            with transaction.atomic():
                if item_id:
                    resolved_profile = self._resolve_item_profile(
                        household=household,
                        item_id=item_id,
                        requested_profile=profile,
                    )
                    credentials = PluggyCredentials.from_environment(
                        profile=resolved_profile
                    )
                    client = PluggyClient(credentials)
                    item_result = sync_item_cards_to_planner(
                        household=household,
                        user=user,
                        client=client,
                        item_id=item_id,
                        owner_profile=resolved_profile,
                        reference_month=reference_month,
                    )
                    summary = {
                        'household_id': household.pk,
                        'profile': resolved_profile,
                        'items_processed': 1,
                        'cards_synced': item_result['cards_synced'],
                        'entries_updated': item_result['entries_updated'],
                        'items': [item_result],
                        'errors': [],
                    }
                else:
                    summary = sync_household_cards(
                        household=household,
                        user=user,
                        profile=profile,
                        reference_month=reference_month,
                    )
                if not options['write']:
                    raise Rollback
        except Rollback:
            pass
        except PluggyError as error:
            raise CommandError(f'Pluggy falhou: {error}') from None

        for item_info in summary['items']:
            self.stdout.write(
                f'item={item_info["item_id"]} perfil={item_info["owner_profile"]} '
                f'cartões={item_info["cards_synced"]} '
                f'registros={item_info["entries_updated"]}'
            )
        for err in summary['errors']:
            self.stdout.write(
                f'erro item={err["item_id"]} perfil={err["profile"]}: '
                f'{err["error"]}'
            )

        self.stdout.write('')
        self.stdout.write(
            f'itens={summary["items_processed"]} '
            f'cartões={summary["cards_synced"]} '
            f'registros={summary["entries_updated"]} '
            f'erros={len(summary["errors"])}'
        )
        if options['write']:
            self.stdout.write('Gravado.')
        else:
            self.stdout.write(
                'Ensaio: nada foi gravado. Use --write para valer.'
            )

    @staticmethod
    def _resolve_item_profile(*, household, item_id, requested_profile):
        if requested_profile != 'all':
            return requested_profile
        existing = PluggyItem.objects.filter(
            household=household, item_id=item_id
        ).first()
        if existing is not None:
            return existing.owner_profile
        return PluggyItem.PROFILE_SELF

    @staticmethod
    def _parse_month(raw_month):
        if not raw_month:
            return None
        text = raw_month.strip()
        if len(text) == 7:
            text = f'{text}-01'
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise CommandError(
                '--month precisa ser AAAA-MM ou AAAA-MM-DD.'
            ) from None

    @staticmethod
    def _household(household_id):
        households = Household.objects.filter(is_active=True)
        if household_id is not None:
            households = households.filter(pk=household_id)
        household = households.order_by('pk').first()
        if household is None:
            raise CommandError('Nenhum Lar ativo encontrado.')
        membership = (
            HouseholdMembership.objects.filter(
                household=household, is_active=True
            )
            .order_by('pk')
            .first()
        )
        if membership is None:
            raise CommandError(f'Lar {household.pk} sem associação ativa.')
        return household, membership.user
