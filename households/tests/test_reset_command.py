"""Emptying a Lar must not lock its owner out of it.

The product has no public sign-up: delete the user and the way back is a
console. So the reset clears money and keeps identity, and it refuses to run
without someone saying so out loud.
"""

import datetime
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase

from accounts.models import Account
from categories.models import Category, CategoryRule
from households.models import FinancialOwner, Household, HouseholdMembership
from households.services import ensure_household_for_user, get_financial_owner
from sync.models import SyncChange
from transactions.models import Transaction

User = get_user_model()


class ResetHouseholdDataCommandTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='reset@example.com', password='password123'
        )
        self.household = ensure_household_for_user(self.user)
        self.owner = get_financial_owner(self.household)
        self.account = Account.objects.create(
            user=self.user,
            household=self.household,
            financial_owner=self.owner,
            name='Nubank',
            type=Account.CHECKING,
            initial_balance=Decimal('0.00'),
        )
        self.category = Category.objects.create(
            user=self.user,
            household=self.household,
            name='Mercado',
            type=Category.EXPENSE,
        )
        CategoryRule.objects.create(
            user=self.user,
            household=self.household,
            category=self.category,
            pattern='EXTRABOM GLORIA',
        )
        Transaction.objects.create(
            user=self.user,
            household=self.household,
            financial_owner=self.owner,
            account=self.account,
            category=self.category,
            description='Compra no débito - EXTRABOM GLORIA',
            amount=Decimal('241.44'),
            date=datetime.date(2026, 8, 4),
            type=Transaction.EXPENSE,
        )

    def test_refuses_to_run_without_an_explicit_yes(self):
        with self.assertRaises(CommandError):
            call_command('reset_household_data', verbosity=0)

        self.assertEqual(Transaction.objects.count(), 1)

    def test_clears_every_trace_of_money(self):
        call_command('reset_household_data', '--yes', verbosity=0)

        self.assertEqual(Transaction.objects.count(), 0)
        self.assertEqual(Account.objects.count(), 0)
        self.assertEqual(Category.objects.count(), 0)
        self.assertEqual(CategoryRule.objects.count(), 0)
        self.assertEqual(SyncChange.objects.count(), 0)

    def test_keeps_the_owner_able_to_log_back_in(self):
        call_command('reset_household_data', '--yes', verbosity=0)

        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(Household.objects.filter(pk=self.household.pk).exists())
        self.assertTrue(
            HouseholdMembership.objects.filter(
                household=self.household, user=self.user, is_active=True
            ).exists()
        )
        self.assertEqual(
            FinancialOwner.objects.filter(household=self.household).count(), 3
        )

    def test_reports_what_it_removed(self):
        out = StringIO()

        call_command('reset_household_data', '--yes', stdout=out)

        report = out.getvalue()
        self.assertIn('transaction=1', report)
        self.assertIn('account=1', report)
        self.assertIn('category=1', report)

    def test_leaves_another_household_untouched(self):
        stranger = User.objects.create_user(
            email='other-reset@example.com', password='password123'
        )
        other_household = ensure_household_for_user(stranger)
        other_owner = get_financial_owner(other_household)
        Account.objects.create(
            user=stranger,
            household=other_household,
            financial_owner=other_owner,
            name='Conta alheia',
            type=Account.CHECKING,
            initial_balance=Decimal('0.00'),
        )

        call_command(
            'reset_household_data', '--yes', '--household', str(self.household.pk),
            verbosity=0,
        )

        self.assertEqual(
            Account.objects.filter(household=other_household).count(), 1
        )
        self.assertEqual(Account.objects.filter(household=self.household).count(), 0)

    def test_running_twice_is_harmless(self):
        call_command('reset_household_data', '--yes', verbosity=0)
        call_command('reset_household_data', '--yes', verbosity=0)

        self.assertEqual(Transaction.objects.count(), 0)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
