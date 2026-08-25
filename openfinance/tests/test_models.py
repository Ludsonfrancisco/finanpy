"""Four connections, nine accounts: the link has to survive being plural.

Each Meu Pluggy connection is one bank, and each brings checking, savings and
card accounts. The Lar boundary has to hold across all of them, in the model and
in the database.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from accounts.models import Account
from households.services import ensure_household_for_user, get_financial_owner
from openfinance.models import PluggyAccountLink, PluggyItem, account_type_for

User = get_user_model()


class AccountTypeMappingTest(TestCase):
    def test_maps_every_subtype_this_connection_actually_returns(self):
        self.assertEqual(
            account_type_for('BANK', 'CHECKING_ACCOUNT'), Account.CHECKING
        )
        self.assertEqual(account_type_for('BANK', 'SAVINGS_ACCOUNT'), Account.SAVINGS)
        self.assertEqual(account_type_for('CREDIT', 'CREDIT_CARD'), Account.CREDIT)

    def test_refuses_a_subtype_nobody_has_seen(self):
        with self.assertRaises(ValueError):
            account_type_for('BANK', 'SOMETHING_NEW')


class PluggyLinkTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='pluggy@example.com', password='password123'
        )
        self.household = ensure_household_for_user(self.user)
        self.owner = get_financial_owner(self.household)
        self.account = self._account(self.user, self.household, self.owner, 'Conta')
        self.item = PluggyItem.objects.create(
            household=self.household,
            item_id='b5098b4a-e2e3-42c7-a2af-50b99704085a',
            connector_id=200,
            connector_name='MeuPluggy',
            status='UPDATED',
        )

    def test_one_household_keeps_several_connections(self):
        for item_id in (
            'd23f9ce0-797c-4d14-8ad0-53ed16155e96',
            '648a7925-01b4-4381-a454-d8bfce2c7b4a',
        ):
            PluggyItem.objects.create(
                household=self.household,
                item_id=item_id,
                connector_id=200,
                connector_name='MeuPluggy',
                status='UPDATED',
            )

        self.assertEqual(
            PluggyItem.objects.filter(household=self.household).count(), 3
        )

    def test_refuses_the_same_connection_twice_in_one_household(self):
        with self.assertRaises(IntegrityError):
            PluggyItem.objects.create(
                household=self.household,
                item_id=self.item.item_id,
                connector_id=200,
                connector_name='MeuPluggy',
                status='UPDATED',
            )

    def test_links_a_pluggy_account_to_a_ledger_account(self):
        link = PluggyAccountLink.objects.create(
            household=self.household,
            item=self.item,
            pluggy_account_id='105ea94d-fba9-4482-b19b-3040180a6181',
            account=self.account,
            pluggy_type='BANK',
            pluggy_subtype='CHECKING_ACCOUNT',
        )

        self.assertEqual(link.account, self.account)
        self.assertTrue(link.is_tracked)

    def test_refuses_the_same_pluggy_account_twice(self):
        PluggyAccountLink.objects.create(
            household=self.household,
            item=self.item,
            pluggy_account_id='105ea94d-fba9-4482-b19b-3040180a6181',
            account=self.account,
            pluggy_type='BANK',
            pluggy_subtype='CHECKING_ACCOUNT',
        )
        second = self._account(self.user, self.household, self.owner, 'Outra')

        with self.assertRaises(IntegrityError):
            PluggyAccountLink.objects.create(
                household=self.household,
                item=self.item,
                pluggy_account_id='105ea94d-fba9-4482-b19b-3040180a6181',
                account=second,
                pluggy_type='BANK',
                pluggy_subtype='CHECKING_ACCOUNT',
            )

    def test_refuses_a_ledger_account_from_another_household(self):
        stranger = User.objects.create_user(
            email='stranger-pluggy@example.com', password='password123'
        )
        other_household = ensure_household_for_user(stranger)
        other_owner = get_financial_owner(other_household)
        foreign = self._account(stranger, other_household, other_owner, 'Alheia')

        link = PluggyAccountLink(
            household=self.household,
            item=self.item,
            pluggy_account_id='105ea94d-fba9-4482-b19b-3040180a6181',
            account=foreign,
            pluggy_type='BANK',
            pluggy_subtype='CHECKING_ACCOUNT',
        )

        with self.assertRaises(ValidationError):
            link.full_clean()

    def test_the_database_refuses_the_boundary_break_even_without_full_clean(self):
        stranger = User.objects.create_user(
            email='trigger-pluggy@example.com', password='password123'
        )
        other_household = ensure_household_for_user(stranger)
        other_owner = get_financial_owner(other_household)
        foreign = self._account(stranger, other_household, other_owner, 'Alheia')

        with self.assertRaises(IntegrityError), transaction.atomic():
            PluggyAccountLink.objects.create(
                household=self.household,
                item=self.item,
                pluggy_account_id='105ea94d-fba9-4482-b19b-3040180a6181',
                account=foreign,
                pluggy_type='BANK',
                pluggy_subtype='CHECKING_ACCOUNT',
            )

    def test_refuses_a_connection_from_another_household(self):
        stranger = User.objects.create_user(
            email='foreign-item@example.com', password='password123'
        )
        other_household = ensure_household_for_user(stranger)
        foreign_item = PluggyItem.objects.create(
            household=other_household,
            item_id='38929d73-0a59-45b7-8765-e9c16f5bb433',
            connector_id=200,
            connector_name='MeuPluggy',
            status='UPDATED',
        )

        link = PluggyAccountLink(
            household=self.household,
            item=foreign_item,
            pluggy_account_id='105ea94d-fba9-4482-b19b-3040180a6181',
            account=self.account,
            pluggy_type='BANK',
            pluggy_subtype='CHECKING_ACCOUNT',
        )

        with self.assertRaises(ValidationError):
            link.full_clean()

    @staticmethod
    def _account(user, household, owner, name):
        return Account.objects.create(
            user=user,
            household=household,
            financial_owner=owner,
            name=name,
            type=Account.CHECKING,
            initial_balance=Decimal('0.00'),
        )
