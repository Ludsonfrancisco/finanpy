from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import Account
from bills.models import BillInstance, RecurringBill
from cards.models import CreditCard, CreditCardExpense, CreditCardInvoice
from categories.models import Category, CategoryRule
from households.models import Household
from imports.models import ImportAccountLink, ImportBatch, ImportRecord, SourceReference
from sync.models import SyncChange
from transactions.models import Transaction

# Ordered so every child is gone before the row it protects. The FKs use
# PROTECT on purpose, so a wrong order fails loudly instead of orphaning money.
PURGE_ORDER = (
    ('source_reference', SourceReference),
    ('import_record', ImportRecord),
    ('import_batch', ImportBatch),
    ('import_account_link', ImportAccountLink),
    ('credit_card_expense', CreditCardExpense),
    ('credit_card_invoice', CreditCardInvoice),
    ('credit_card', CreditCard),
    ('bill_instance', BillInstance),
    ('recurring_bill', RecurringBill),
    ('transaction', Transaction),
    ('category_rule', CategoryRule),
    ('category', Category),
    ('account', Account),
    ('sync_change', SyncChange),
)

# Never touched: the user, the Lar, the membership and the financial owners.
# This product has no public sign-up — deleting identity leaves no way back in.


class Command(BaseCommand):
    help = (
        'Apaga todo o dado financeiro de um Lar, preservando usuário, Lar, '
        'associação e responsáveis. Exige --yes.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--yes',
            action='store_true',
            help='Confirma a exclusão. Sem esta flag o comando não faz nada.',
        )
        parser.add_argument(
            '--household',
            type=int,
            default=None,
            help='Restringe a um Lar por id. Sem isto, atinge todos os Lares.',
        )

    def handle(self, *args, **options):
        if not options['yes']:
            raise CommandError(
                'Recusado: passe --yes para confirmar a exclusão do dado '
                'financeiro. Faça um backup verificado antes.'
            )

        households = Household.objects.all()
        if options['household'] is not None:
            households = households.filter(pk=options['household'])
            if not households.exists():
                raise CommandError(f'Lar {options["household"]} não existe.')

        household_ids = list(households.values_list('pk', flat=True))
        verbosity = options.get('verbosity', 1)

        removed = {}
        with transaction.atomic():
            for label, model in PURGE_ORDER:
                queryset = self._scope(model, household_ids)
                removed[label] = queryset.count()
                queryset.delete()

        if verbosity:
            report = ' '.join(
                f'{label}={removed[label]}' for label, _ in PURGE_ORDER
            )
            self.stdout.write(f'households={len(household_ids)} {report}')
            self.stdout.write(
                'preservado: usuário, Lar, associação e responsáveis'
            )

    @staticmethod
    def _scope(model, household_ids):
        if hasattr(model, 'household_id'):
            return model.objects.filter(household_id__in=household_ids)
        return model.objects.all()
