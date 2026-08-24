from django.core.management.base import BaseCommand
from django.db import transaction

from categories.defaults import ensure_default_categories
from households.models import Household, HouseholdMembership


class Command(BaseCommand):
    help = 'Cria as categorias iniciais que faltam em cada Lar ativo.'

    def handle(self, *args, **options):
        verbosity = options.get('verbosity', 1)
        for household in Household.objects.filter(is_active=True).order_by('pk'):
            membership = (
                HouseholdMembership.objects.filter(
                    household=household, is_active=True
                )
                .order_by('pk')
                .first()
            )
            if membership is None:
                if verbosity:
                    self.stdout.write(
                        f'household={household.pk} skipped=no_active_membership'
                    )
                continue
            with transaction.atomic():
                created = ensure_default_categories(
                    household=household, user=membership.user
                )
            if verbosity:
                self.stdout.write(
                    f'household={household.pk} created={len(created)}'
                )
