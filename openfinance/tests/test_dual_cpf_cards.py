"""Tests for Dual-CPF Meu Pluggy support and credit card sync into planner."""

import datetime
import io
import json
import os
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from accounts.models import Account
from households.models import FinancialOwner
from households.services import ensure_household_for_user
from openfinance.card_sync import (
    sync_household_cards,
    sync_item_cards_to_planner,
)
from openfinance.client import (
    PluggyAuthError,
    PluggyClient,
    PluggyCredentials,
    PluggyRequestError,
)
from openfinance.ingestion import link_item_accounts
from openfinance.models import PluggyAccountLink, PluggyItem
from openfinance.tests.support import FakePluggyServer, json_route
from openfinance.webhooks import PluggyWebhookView
from planner.models import (
    CardRecurringRule,
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
)

User = get_user_model()

SYNTHETIC_ENV_KEYS = (
    'PLUGGY_CLIENT_ID',
    'PLUGGY_CLIENT_SECRET',
    'PLUGGY_SPOUSE_CLIENT_ID',
    'PLUGGY_SPOUSE_CLIENT_SECRET',
    'PLUGGY_BASE_URL',
)


def _clean_env(extra=None):
    cleaned = {
        key: value
        for key, value in os.environ.items()
        if key not in SYNTHETIC_ENV_KEYS
    }
    if extra:
        cleaned.update(extra)
    return cleaned


class FakeCardClient:
    def __init__(
        self,
        *,
        accounts=None,
        bills_by_account=None,
        transactions_by_account=None,
        bills_error=None,
        item=None,
    ):
        self._accounts = accounts or []
        self._bills_by_account = bills_by_account or {}
        self._transactions_by_account = transactions_by_account or {}
        self._bills_error = bills_error
        self._item = item or {}
        self.bills_calls = []

    def item(self, *, item_id):
        return {
            'id': item_id,
            'status': 'UPDATED',
            'connector': {'id': 200, 'name': 'MeuPluggy'},
            **self._item,
        }

    def accounts(self, *, item_id):
        return self._accounts

    def credit_card_bills(self, *, account_id):
        self.bills_calls.append(account_id)
        if self._bills_error is not None:
            raise self._bills_error
        return self._bills_by_account.get(account_id, [])

    def transactions(self, *, account_id, since=None):
        return self._transactions_by_account.get(account_id, [])


def card_account(
    account_id,
    *,
    name='Cartão Principal',
    marketing_name=None,
    balance=1250.45,
    balance_due_date='2026-08-15T00:00:00.000Z',
    credit_limit=None,
    available_credit_limit=None,
):
    credit_data = {}
    if balance_due_date is not None:
        credit_data['balanceDueDate'] = balance_due_date
    if credit_limit is not None:
        credit_data['creditLimit'] = credit_limit
    if available_credit_limit is not None:
        credit_data['availableCreditLimit'] = available_credit_limit
    payload = {
        'id': account_id,
        'type': 'CREDIT',
        'subtype': 'CREDIT_CARD',
        'currencyCode': 'BRL',
        'name': name,
        'balance': balance,
        'creditData': credit_data,
    }
    if marketing_name is not None:
        payload['marketingName'] = marketing_name
    return payload


def checking_account(account_id, *, name='Conta Corrente'):
    return {
        'id': account_id,
        'type': 'BANK',
        'subtype': 'CHECKING_ACCOUNT',
        'currencyCode': 'BRL',
        'name': name,
        'balance': 500.00,
    }


class DualCpfCredentialsAndBillsClientTest(SimpleTestCase):
    def test_from_environment_reads_self_and_spouse_profiles(self):
        env = _clean_env(
            {
                'PLUGGY_CLIENT_ID': 'synthetic-client-id-1',
                'PLUGGY_CLIENT_SECRET': 'synthetic-client-secret-1',
                'PLUGGY_SPOUSE_CLIENT_ID': 'synthetic-client-id-2',
                'PLUGGY_SPOUSE_CLIENT_SECRET': 'synthetic-client-secret-2',
            }
        )
        with mock.patch.dict(os.environ, env, clear=True):
            self_creds = PluggyCredentials.from_environment('self')
            spouse_creds = PluggyCredentials.from_environment('spouse')
            profiles = PluggyCredentials.configured_profiles()

        self.assertEqual(self_creds.client_id, 'synthetic-client-id-1')
        self.assertEqual(spouse_creds.client_id, 'synthetic-client-id-2')
        self.assertEqual(profiles, ['self', 'spouse'])

    def test_configured_profiles_handles_partial_and_empty_configurations(self):
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            self.assertEqual(PluggyCredentials.configured_profiles(), [])

        only_self = _clean_env(
            {
                'PLUGGY_CLIENT_ID': 'synthetic-client-id-1',
                'PLUGGY_CLIENT_SECRET': 'synthetic-client-secret-1',
            }
        )
        with mock.patch.dict(os.environ, only_self, clear=True):
            self.assertEqual(PluggyCredentials.configured_profiles(), ['self'])

        only_spouse = _clean_env(
            {
                'PLUGGY_SPOUSE_CLIENT_ID': 'synthetic-client-id-2',
                'PLUGGY_SPOUSE_CLIENT_SECRET': 'synthetic-client-secret-2',
            }
        )
        with mock.patch.dict(os.environ, only_spouse, clear=True):
            self.assertEqual(PluggyCredentials.configured_profiles(), ['spouse'])

    def test_unknown_profile_or_missing_spouse_credentials_raises_auth_error(self):
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            with self.assertRaises(PluggyAuthError):
                PluggyCredentials.from_environment('other')
            with self.assertRaises(PluggyAuthError) as raised:
                PluggyCredentials.from_environment('spouse')

        self.assertIn('PLUGGY_SPOUSE_CLIENT_ID', str(raised.exception))

    def test_blank_base_url_env_var_falls_back_to_default(self):
        for blank in ('', '   '):
            env = _clean_env(
                {
                    'PLUGGY_CLIENT_ID': 'synthetic-client-id-1',
                    'PLUGGY_CLIENT_SECRET': 'synthetic-client-secret-1',
                    'PLUGGY_BASE_URL': blank,
                }
            )
            with mock.patch.dict(os.environ, env, clear=True):
                creds = PluggyCredentials.from_environment('self')
            self.assertEqual(creds.base_url, 'https://api.pluggy.ai')

    def test_credit_card_bills_calls_bills_endpoint_over_http(self):
        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/bills'): json_route(
                {
                    'results': [
                        {
                            'id': 'bill-1',
                            'dueDate': '2026-08-10T00:00:00.000Z',
                            'totalAmount': 899.90,
                        }
                    ]
                }
            ),
        }
        with FakePluggyServer(routes) as server:
            client = PluggyClient(
                PluggyCredentials(
                    client_id='synthetic-client-id-1',
                    client_secret='synthetic-client-secret-1',
                    base_url=server.base_url,
                )
            )
            bills = client.credit_card_bills(account_id='synthetic-card-1')

            request = [r for r in server.requests if r.path.startswith('/bills')][0]
            self.assertIn('accountId=synthetic-card-1', request.path)
            self.assertEqual(len(bills), 1)
            self.assertEqual(bills[0]['id'], 'bill-1')

    def test_credit_card_bills_404_raises_request_error(self):
        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
        }
        with FakePluggyServer(routes) as server:
            client = PluggyClient(
                PluggyCredentials(
                    client_id='synthetic-client-id-1',
                    client_secret='synthetic-client-secret-1',
                    base_url=server.base_url,
                )
            )
            with self.assertRaises(PluggyRequestError) as raised:
                client.credit_card_bills(account_id='synthetic-card-1')

        self.assertEqual(raised.exception.status, 404)


class DualCpfCardSyncTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='cards@example.com', password='synthetic-password-1'
        )
        self.household = ensure_household_for_user(self.user)
        self.self_owner = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        self.spouse_owner = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SPOUSE
        )
        self.reference_month = datetime.date(2026, 8, 20)

    def test_link_item_accounts_persists_spouse_profile_and_owner(self):
        client = FakeCardClient(
            accounts=[
                checking_account('spouse-checking-1'),
                card_account('spouse-card-1', marketing_name='Inter Black'),
            ]
        )

        link_item_accounts(
            household=self.household,
            user=self.user,
            client=client,
            item_id='synthetic-spouse-item-1',
            owner_profile=PluggyItem.PROFILE_SPOUSE,
        )

        item = PluggyItem.objects.get(
            household=self.household, item_id='synthetic-spouse-item-1'
        )
        self.assertEqual(item.owner_profile, PluggyItem.PROFILE_SPOUSE)
        accounts = Account.objects.filter(household=self.household)
        self.assertEqual(accounts.count(), 2)
        for account in accounts:
            self.assertEqual(account.financial_owner, self.spouse_owner)

    def test_sync_item_cards_creates_distinct_self_and_spouse_cards(self):
        self_client = FakeCardClient(
            accounts=[
                checking_account('self-checking'),
                card_account(
                    'self-card-1',
                    marketing_name='Nubank Ultravioleta',
                    balance=-1450.73,
                    balance_due_date='2026-08-12T00:00:00.000Z',
                ),
            ]
        )
        spouse_client = FakeCardClient(
            accounts=[
                card_account(
                    'spouse-card-1',
                    marketing_name='Itaú Personalité',
                    balance=890.07,
                    balance_due_date='2026-08-25',
                ),
            ]
        )

        self_result = sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=self_client,
            item_id='synthetic-item-self',
            owner_profile=PluggyItem.PROFILE_SELF,
            reference_month=self.reference_month,
        )
        spouse_result = sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=spouse_client,
            item_id='synthetic-item-spouse',
            owner_profile=PluggyItem.PROFILE_SPOUSE,
            reference_month=self.reference_month,
        )

        self.assertEqual(
            self_result,
            {
                'item_id': 'synthetic-item-self',
                'owner_profile': 'self',
                'cards_synced': 1,
                'bank_accounts_synced': 1,
                'entries_updated': 1,
            },
        )
        self.assertEqual(
            spouse_result,
            {
                'item_id': 'synthetic-item-spouse',
                'owner_profile': 'spouse',
                'cards_synced': 1,
                'bank_accounts_synced': 0,
                'entries_updated': 1,
            },
        )

        items = MonthlyPlanItem.objects.filter(household=self.household)
        self.assertEqual(items.count(), 2)

        self_link = PluggyAccountLink.objects.get(pluggy_account_id='self-card-1')
        spouse_link = PluggyAccountLink.objects.get(
            pluggy_account_id='spouse-card-1'
        )
        self_plan = items.get(pluggy_account_link=self_link)
        spouse_plan = items.get(pluggy_account_link=spouse_link)

        self.assertEqual(self_plan.financial_owner, self.self_owner)
        self.assertEqual(self_plan.direction, MonthlyPlanItem.EXPENSE)
        self.assertEqual(self_plan.debt_type, MonthlyPlanItem.CARD)
        self.assertEqual(self_plan.name, 'Cartão Nubank Ultravioleta')
        self.assertEqual(self_plan.due_day, 12)
        self.assertEqual(self_plan.start_month, datetime.date(2026, 8, 1))

        self.assertEqual(spouse_plan.financial_owner, self.spouse_owner)
        self.assertEqual(spouse_plan.name, 'Cartão Itaú Personalité')
        self.assertEqual(spouse_plan.due_day, 25)

        self_entry = MonthlyEntry.objects.get(
            household=self.household,
            item=self_plan,
            month=datetime.date(2026, 8, 1),
        )
        spouse_entry = MonthlyEntry.objects.get(
            household=self.household,
            item=spouse_plan,
            month=datetime.date(2026, 8, 1),
        )
        self.assertEqual(self_entry.amount, Decimal('1450.73'))
        self.assertEqual(spouse_entry.amount, Decimal('890.07'))

        for item_id in ('synthetic-item-self', 'synthetic-item-spouse'):
            pluggy_item = PluggyItem.objects.get(
                household=self.household, item_id=item_id
            )
            self.assertIsNotNone(pluggy_item.last_synced_at)

    def test_sync_preserves_is_paid_and_does_not_guess_missing_due_day(self):
        first_client = FakeCardClient(
            accounts=[
                card_account(
                    'card-no-due',
                    marketing_name='Cartão C6',
                    balance=500.00,
                    balance_due_date=None,
                )
            ]
        )
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=first_client,
            item_id='synthetic-item-c6',
            reference_month=self.reference_month,
        )

        plan_item = MonthlyPlanItem.objects.get(household=self.household)
        self.assertIsNone(plan_item.due_day)
        self.assertEqual(plan_item.name, 'Cartão C6')

        paid_time = timezone.now()
        entry = MonthlyEntry.objects.get(
            household=self.household,
            item=plan_item,
            month=datetime.date(2026, 8, 1),
        )
        entry.is_paid = True
        entry.paid_at = paid_time
        entry.save()

        second_client = FakeCardClient(
            accounts=[
                card_account(
                    'card-no-due',
                    marketing_name='Cartão C6',
                    balance=612.34,
                    balance_due_date='not-a-date',
                )
            ]
        )
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=second_client,
            item_id='synthetic-item-c6',
            reference_month=self.reference_month,
        )

        plan_item.refresh_from_db()
        entry.refresh_from_db()
        self.assertIsNone(plan_item.due_day)
        self.assertEqual(entry.amount, Decimal('612.34'))
        self.assertTrue(entry.is_paid)
        self.assertEqual(entry.paid_at, paid_time)

    def test_sync_handles_multi_month_bills_and_graceful_404_fallback(self):
        bills_client = FakeCardClient(
            accounts=[
                card_account(
                    'card-bills',
                    marketing_name='BTG Black',
                    balance=2100.55,
                    balance_due_date='2026-08-18T00:00:00.000Z',
                )
            ],
            bills_by_account={
                'card-bills': [
                    {
                        'id': 'bill-jul',
                        'dueDate': '2026-07-18T00:00:00.000Z',
                        'totalAmount': 1980.10,
                    },
                    {
                        'id': 'bill-aug',
                        'dueDate': '2026-08-18T00:00:00.000Z',
                        'totalAmount': 2150.25,
                    },
                    {
                        'id': 'bill-sep',
                        'dueDate': '2026-09-18T00:00:00.000Z',
                        'totalAmount': 430.00,
                    },
                ]
            },
        )

        result = sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=bills_client,
            item_id='synthetic-item-btg',
            reference_month=self.reference_month,
        )

        self.assertEqual(result['cards_synced'], 1)
        self.assertEqual(result['entries_updated'], 3)

        plan_item = MonthlyPlanItem.objects.get(household=self.household)
        self.assertEqual(plan_item.start_month, datetime.date(2026, 7, 1))
        entries = {
            e.month: e.amount
            for e in MonthlyEntry.objects.filter(
                household=self.household, item=plan_item
            )
        }
        self.assertEqual(
            entries,
            {
                datetime.date(2026, 7, 1): Decimal('1980.10'),
                datetime.date(2026, 8, 1): Decimal('2150.25'),
                datetime.date(2026, 9, 1): Decimal('430.00'),
            },
        )

        fallback_client = FakeCardClient(
            accounts=[
                card_account(
                    'card-404',
                    marketing_name='Santander SX',
                    balance=321.09,
                    balance_due_date='2026-08-05',
                )
            ],
            bills_error=PluggyRequestError('Pluggy respondeu HTTP 404.', status=404),
        )
        fallback_result = sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=fallback_client,
            item_id='synthetic-item-santander',
            reference_month=self.reference_month,
        )

        self.assertEqual(fallback_result['cards_synced'], 1)
        self.assertEqual(fallback_result['entries_updated'], 1)
        santander_entry = MonthlyEntry.objects.get(
            household=self.household,
            item__name='Cartão Santander SX',
            month=datetime.date(2026, 8, 1),
        )
        self.assertEqual(santander_entry.amount, Decimal('321.09'))

    def test_sync_household_cards_across_profiles_and_household_isolation(self):
        PluggyItem.objects.create(
            household=self.household,
            owner_profile=PluggyItem.PROFILE_SELF,
            item_id='item-self-1',
            connector_id=200,
            connector_name='MeuPluggy',
            status='UPDATED',
        )
        PluggyItem.objects.create(
            household=self.household,
            owner_profile=PluggyItem.PROFILE_SPOUSE,
            item_id='item-spouse-1',
            connector_id=200,
            connector_name='MeuPluggy',
            status='UPDATED',
        )

        other_user = User.objects.create_user(
            email='other-household@example.com', password='synthetic-password-2'
        )
        other_household = ensure_household_for_user(other_user)
        PluggyItem.objects.create(
            household=other_household,
            owner_profile=PluggyItem.PROFILE_SELF,
            item_id='item-other-household',
            connector_id=200,
            connector_name='MeuPluggy',
            status='UPDATED',
        )

        clients_by_profile = {
            PluggyItem.PROFILE_SELF: FakeCardClient(
                accounts=[
                    card_account(
                        'self-acc-1', marketing_name='XP Visa', balance=1000.00
                    )
                ]
            ),
            PluggyItem.PROFILE_SPOUSE: FakeCardClient(
                accounts=[
                    card_account(
                        'spouse-acc-1', marketing_name='Bradesco', balance=750.50
                    )
                ]
            ),
        }
        factory_calls = []

        def client_factory(profile):
            factory_calls.append(profile)
            return clients_by_profile[profile]

        summary = sync_household_cards(
            household=self.household,
            user=self.user,
            profile='all',
            reference_month=self.reference_month,
            client_factory=client_factory,
        )

        self.assertEqual(summary['items_processed'], 2)
        self.assertEqual(summary['cards_synced'], 2)
        self.assertEqual(summary['entries_updated'], 2)
        self.assertEqual(summary['errors'], [])
        self.assertEqual(sorted(factory_calls), ['self', 'spouse'])

        self.assertEqual(
            MonthlyPlanItem.objects.filter(household=self.household).count(), 2
        )
        self.assertEqual(
            MonthlyPlanItem.objects.filter(household=other_household).count(), 0
        )

        spouse_only = sync_household_cards(
            household=self.household,
            user=self.user,
            profile=PluggyItem.PROFILE_SPOUSE,
            reference_month=self.reference_month,
            client_factory=client_factory,
        )
        self.assertEqual(spouse_only['items_processed'], 1)
        self.assertEqual(spouse_only['items'][0]['owner_profile'], 'spouse')

    def test_sync_household_cards_collects_profile_errors_without_leaking_secrets(
        self,
    ):
        PluggyItem.objects.create(
            household=self.household,
            owner_profile=PluggyItem.PROFILE_SELF,
            item_id='item-self-ok',
            connector_id=200,
            connector_name='MeuPluggy',
            status='UPDATED',
        )
        PluggyItem.objects.create(
            household=self.household,
            owner_profile=PluggyItem.PROFILE_SPOUSE,
            item_id='item-spouse-missing-env',
            connector_id=200,
            connector_name='MeuPluggy',
            status='UPDATED',
        )

        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/items/item-self-ok'): json_route(
                {
                    'id': 'item-self-ok',
                    'status': 'UPDATED',
                    'connector': {'id': 200, 'name': 'MeuPluggy'},
                }
            ),
            ('GET', '/accounts'): json_route(
                {
                    'results': [
                        card_account(
                            'self-http-card',
                            marketing_name='Nubank',
                            balance=300.00,
                        )
                    ]
                }
            ),
        }
        with FakePluggyServer(routes) as server:
            env = _clean_env(
                {
                    'PLUGGY_CLIENT_ID': 'synthetic-client-id-1',
                    'PLUGGY_CLIENT_SECRET': 'synthetic-client-secret-1',
                    'PLUGGY_BASE_URL': server.base_url,
                }
            )
            with mock.patch.dict(os.environ, env, clear=True):
                summary = sync_household_cards(
                    household=self.household,
                    user=self.user,
                    profile='all',
                    reference_month=self.reference_month,
                )

        self.assertEqual(summary['items_processed'], 1)
        self.assertEqual(summary['cards_synced'], 1)
        self.assertEqual(len(summary['errors']), 1)
        self.assertEqual(summary['errors'][0]['profile'], 'spouse')
        self.assertNotIn(
            'synthetic-client-secret-1', summary['errors'][0]['error']
        )

    def test_pluggy_sync_cards_command_dry_run_and_write(self):
        routes = {
            ('POST', '/auth'): json_route({'apiKey': 'synthetic-api-key-1'}),
            ('GET', '/items/synthetic-cmd-item'): json_route(
                {
                    'id': 'synthetic-cmd-item',
                    'status': 'UPDATED',
                    'connector': {'id': 200, 'name': 'MeuPluggy'},
                }
            ),
            ('GET', '/accounts'): json_route(
                {
                    'results': [
                        card_account(
                            'cmd-card-1',
                            marketing_name='Inter',
                            balance=420.50,
                            balance_due_date='2026-08-10',
                        )
                    ]
                }
            ),
            ('GET', '/bills'): json_route({'results': []}),
        }
        with FakePluggyServer(routes) as server:
            env = _clean_env(
                {
                    'PLUGGY_SPOUSE_CLIENT_ID': 'synthetic-client-id-2',
                    'PLUGGY_SPOUSE_CLIENT_SECRET': 'synthetic-client-secret-2',
                    'PLUGGY_BASE_URL': server.base_url,
                }
            )
            with mock.patch.dict(os.environ, env, clear=True):
                dry_out = io.StringIO()
                call_command(
                    'pluggy_sync_cards',
                    '--profile',
                    'spouse',
                    '--item',
                    'synthetic-cmd-item',
                    '--household',
                    str(self.household.pk),
                    '--month',
                    '2026-08',
                    stdout=dry_out,
                )
                self.assertIn('Ensaio', dry_out.getvalue())
                self.assertEqual(
                    MonthlyPlanItem.objects.filter(household=self.household).count(),
                    0,
                )

                write_out = io.StringIO()
                call_command(
                    'pluggy_sync_cards',
                    '--profile',
                    'spouse',
                    '--item',
                    'synthetic-cmd-item',
                    '--household',
                    str(self.household.pk),
                    '--month',
                    '2026-08',
                    '--write',
                    stdout=write_out,
                )
                self.assertIn('Gravado.', write_out.getvalue())

        plan_item = MonthlyPlanItem.objects.get(household=self.household)
        self.assertEqual(plan_item.financial_owner, self.spouse_owner)
        self.assertEqual(plan_item.name, 'Cartão Inter')
        self.assertEqual(plan_item.due_day, 10)
        entry = MonthlyEntry.objects.get(
            household=self.household,
            item=plan_item,
            month=datetime.date(2026, 8, 1),
        )
        self.assertEqual(entry.amount, Decimal('420.50'))

    def test_bank_name_detection_negative_bill_paid_detection_and_next_cycle_projection(
        self,
    ):
        # Simulate real Pluggy shape on 2026-12-14:
        # 1) Nubank ('Nu Pagamentos S.A.') with card named 'gold', Dec bill FULL_PAYMENT,
        #    and open balance after dueDate (2026-12-11) -> projected ONLY into Jan (next month).
        # 2) Banco Inter ('BANCO INTER') with card named 'GOLD', Dec bill negative (-20.26),
        #    Nov bill FULL_PAYMENT, and open balance after dueDate (2026-12-12) -> Jan only.
        # 3) Itaú ('itau') with Nov bill paid via OTHER_PAYMENT matching total.
        nu_client = FakeCardClient(
            accounts=[
                checking_account(
                    'nu-chk',
                    name='Nu Pagamentos S.A. - Instituição de Pagamento',
                ),
                card_account(
                    'nu-card',
                    name='gold',
                    balance=2803.64,
                    balance_due_date='2026-12-11',
                ),
            ],
            bills_by_account={
                'nu-card': [
                    {
                        'id': 'nu-dec',
                        'dueDate': '2026-12-11T00:00:00.000Z',
                        'totalAmount': 4647.7302,
                        'payments': [
                            {
                                'valueType': 'FULL_PAYMENT',
                                'paymentDate': '2026-12-04T00:00:00.000Z',
                                'amount': 4647.73,
                            }
                        ],
                    }
                ]
            },
        )
        inter_client = FakeCardClient(
            accounts=[
                checking_account('inter-chk', name='BANCO INTER'),
                card_account(
                    'inter-card',
                    name='GOLD',
                    balance=2464.74,
                    balance_due_date='2026-12-12',
                ),
            ],
            bills_by_account={
                'inter-card': [
                    {
                        'id': 'inter-dec',
                        'dueDate': '2026-12-12T00:00:00.000Z',
                        'totalAmount': -20.26,
                        'payments': [],
                    },
                    {
                        'id': 'inter-nov',
                        'dueDate': '2026-11-12T00:00:00.000Z',
                        'totalAmount': 3086.25,
                        'payments': [
                            {
                                'valueType': 'FULL_PAYMENT',
                                'paymentDate': '2026-11-12T00:00:00.000Z',
                                'amount': 3086.25,
                            }
                        ],
                    },
                ]
            },
        )
        itau_client = FakeCardClient(
            accounts=[
                checking_account('itau-chk', name='itau'),
                card_account(
                    'itau-card',
                    name='Itaú Click Múltiplo MC Plat',
                    balance=0,
                    balance_due_date='2026-12-10',
                ),
            ],
            bills_by_account={
                'itau-card': [
                    {
                        'id': 'itau-nov',
                        'dueDate': '2026-11-10T00:00:00.000Z',
                        'totalAmount': 36.65,
                        'payments': [
                            {
                                'valueType': 'OTHER_PAYMENT',
                                'paymentDate': '2026-11-08T00:00:00.000Z',
                                'amount': 36.65,
                            }
                        ],
                    }
                ]
            },
        )

        ref_dec14 = datetime.date(2026, 12, 14)
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=nu_client,
            item_id='real-shape-nu',
            reference_month=ref_dec14,
        )
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=inter_client,
            item_id='real-shape-inter',
            reference_month=ref_dec14,
        )
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=itau_client,
            item_id='real-shape-itau',
            reference_month=ref_dec14,
        )

        nu_item = MonthlyPlanItem.objects.get(
            household=self.household, name='Cartão Nubank (gold)'
        )
        inter_item = MonthlyPlanItem.objects.get(
            household=self.household, name='Cartão Inter (GOLD)'
        )
        itau_item = MonthlyPlanItem.objects.get(
            household=self.household, name='Cartão Itaú Click Múltiplo MC Plat'
        )

        # No phantom repeating default amount in future months (Feb, Mar, ...)
        self.assertEqual(nu_item.default_amount, Decimal('0.00'))
        self.assertEqual(inter_item.default_amount, Decimal('0.00'))

        # Dec Nubank bill paid via FULL_PAYMENT; open balance goes to Jan (unpaid)
        nu_dec = MonthlyEntry.objects.get(item=nu_item, month=datetime.date(2026, 12, 1))
        self.assertEqual(nu_dec.amount, Decimal('4647.73'))
        self.assertTrue(nu_dec.is_paid)
        self.assertIsNotNone(nu_dec.paid_at)

        nu_jan = MonthlyEntry.objects.get(item=nu_item, month=datetime.date(2027, 1, 1))
        self.assertEqual(nu_jan.amount, Decimal('2803.64'))
        self.assertFalse(nu_jan.is_paid)
        self.assertFalse(
            MonthlyEntry.objects.filter(
                item=nu_item, month=datetime.date(2027, 2, 1)
            ).exists()
        )

        # Inter negative Dec bill (-20.26) -> 0.00 & paid; open balance goes to Jan
        inter_dec = MonthlyEntry.objects.get(
            item=inter_item, month=datetime.date(2026, 12, 1)
        )
        self.assertEqual(inter_dec.amount, Decimal('0.00'))
        self.assertTrue(inter_dec.is_paid)

        inter_jan = MonthlyEntry.objects.get(
            item=inter_item, month=datetime.date(2027, 1, 1)
        )
        self.assertEqual(inter_jan.amount, Decimal('2464.74'))
        self.assertFalse(inter_jan.is_paid)

        # Itaú Nov paid via OTHER_PAYMENT matching totalAmount
        itau_nov = MonthlyEntry.objects.get(
            item=itau_item, month=datetime.date(2026, 11, 1)
        )
        self.assertEqual(itau_nov.amount, Decimal('36.65'))
        self.assertTrue(itau_nov.is_paid)


class PluggySyncTransactionBoundaryTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='sync-tx-boundary@example.com',
            password='pass-tx-boundary',
        )
        self.household = ensure_household_for_user(self.user)

    def test_remote_calls_happen_outside_atomic_block_and_accounts_fetched_once(self):
        observed_in_atomic = []
        accounts_calls = []

        class RecordingClient:
            def item(self, *, item_id):
                observed_in_atomic.append(('item', connection.in_atomic_block))
                return {
                    'id': item_id,
                    'status': 'UPDATED',
                    'connector': {'id': 200, 'name': 'MeuPluggy'},
                }

            def accounts(self, *, item_id):
                observed_in_atomic.append(('accounts', connection.in_atomic_block))
                accounts_calls.append(item_id)
                return [
                    checking_account('chk-tx-1', name='Itau'),
                    card_account(
                        'card-tx-1',
                        name='Click',
                        balance=500.00,
                        balance_due_date='2026-12-10T00:00:00.000Z',
                    ),
                ]

            def credit_card_bills(self, *, account_id):
                observed_in_atomic.append(('bills', connection.in_atomic_block))
                return [
                    {
                        'id': 'bill-tx-1',
                        'dueDate': '2026-12-10T00:00:00.000Z',
                        'totalAmount': 500.00,
                    }
                ]

            def transactions(self, *, account_id, since=None):
                observed_in_atomic.append(('transactions', connection.in_atomic_block))
                return []

        client = RecordingClient()
        link_item_accounts(
            household=self.household,
            user=self.user,
            client=client,
            item_id='tx-boundary-link',
        )
        self.assertEqual(
            observed_in_atomic,
            [('item', False), ('accounts', False)],
        )

        observed_in_atomic.clear()
        accounts_calls.clear()

        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=client,
            item_id='tx-boundary-sync',
            reference_month=datetime.date(2026, 12, 5),
        )
        self.assertEqual(accounts_calls, ['tx-boundary-sync'])
        self.assertEqual(
            observed_in_atomic,
            [
                ('item', False),
                ('accounts', False),
                ('bills', False),
                ('transactions', False),
            ],
        )


class PluggyCardMonthlyScheduleAndRecoveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='card-schedule@example.com',
            password='pass-card-schedule',
        )
        self.household = ensure_household_for_user(self.user)
        self.ref_dec14 = datetime.date(2026, 12, 14)

    def test_preemitted_forecast_months_and_payment_exclusion(self):
        nu_client = FakeCardClient(
            accounts=[
                checking_account('nu-chk', name='Nu Pagamentos'),
                card_account(
                    'nu-card',
                    name='gold',
                    balance=2803.64,
                    balance_due_date='2026-12-11T00:00:00.000Z',
                ),
            ],
            bills_by_account={
                'nu-card': [
                    {
                        'id': 'nu-bill-dec',
                        'dueDate': '2026-12-11T00:00:00.000Z',
                        'totalAmount': 4647.73,
                        'payments': [
                            {
                                'valueType': 'FULL_PAYMENT',
                                'paymentDate': '2026-12-04T00:00:00.000Z',
                                'amount': 4647.73,
                            }
                        ],
                    }
                ]
            },
            transactions_by_account={
                'nu-card': [
                    # Payment credit under 2027-01 must NOT reduce Jan purchases
                    {
                        'id': 'nu-pay-dec',
                        'date': '2026-12-04T00:00:00.000Z',
                        'amount': -4647.73,
                        'category': 'Credit card payment',
                        'description': 'Pagamento recebido',
                        'creditCardMetadata': {'billForecastDate': '2027-01'},
                    },
                    {
                        'id': 'nu-jan-1',
                        'date': '2026-12-10T00:00:00.000Z',
                        'amount': 1584.69,
                        'description': 'Supermercado',
                        'creditCardMetadata': {'billForecastDate': '2027-01'},
                    },
                    {
                        'id': 'nu-jan-2',
                        'date': '2026-12-12T00:00:00.000Z',
                        'amount': 372.59,
                        'description': 'Loja 1/6',
                        'creditCardMetadata': {'billForecastDate': '2027-01'},
                    },
                    {
                        'id': 'nu-fev-1',
                        'date': '2027-01-12T00:00:00.000Z',
                        'amount': 372.59,
                        'description': 'Loja 2/6',
                        'creditCardMetadata': {'billForecastDate': '2027-02'},
                    },
                    {
                        'id': 'nu-mar-1',
                        'date': '2027-02-12T00:00:00.000Z',
                        'amount': 186.55,
                        'description': 'Loja 3/6',
                        'creditCardMetadata': {'billForecastDate': '2027-03'},
                    },
                    {
                        'id': 'nu-jun-1',
                        'date': '2027-05-12T00:00:00.000Z',
                        'amount': 76.16,
                        'description': 'Loja 6/6',
                        'creditCardMetadata': {'billForecastDate': '2027-06'},
                    },
                ]
            },
        )
        mp_client = FakeCardClient(
            accounts=[
                card_account(
                    'mp-card',
                    name='Mercado Pago',
                    balance=1190.35,
                    balance_due_date='2026-12-10T00:00:00.000Z',
                )
            ],
            bills_by_account={
                'mp-card': [
                    {
                        'id': 'mp-bill-dec',
                        'dueDate': '2026-12-10T00:00:00.000Z',
                        'totalAmount': 0,
                        'payments': [],
                    }
                ]
            },
            transactions_by_account={
                'mp-card': [
                    {
                        'id': 'mp-dec-1',
                        'amount': 453.27,
                        'creditCardMetadata': {'billId': 'mp-bill-dec'},
                    },
                    {
                        'id': 'mp-jan-1',
                        'amount': 375.44,
                        'creditCardMetadata': {'billForecastDate': '2027-01'},
                    },
                    {
                        'id': 'mp-fev-1',
                        'amount': 246.19,
                        'creditCardMetadata': {'billForecastDate': '2027-02'},
                    },
                    {
                        'id': 'mp-jul-1',
                        'amount': 24.91,
                        'creditCardMetadata': {'billForecastDate': '2027-07'},
                    },
                ]
            },
        )

        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=nu_client,
            item_id='sched-nu',
            reference_month=self.ref_dec14,
        )
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=mp_client,
            item_id='sched-mp',
            reference_month=self.ref_dec14,
        )

        nu_item = MonthlyPlanItem.objects.get(
            household=self.household, name='Cartão Nubank (gold)'
        )
        self.assertEqual(
            MonthlyEntry.objects.get(item=nu_item, month=datetime.date(2027, 1, 1)).amount,
            Decimal('1957.28'),
        )
        self.assertEqual(
            MonthlyEntry.objects.get(item=nu_item, month=datetime.date(2027, 2, 1)).amount,
            Decimal('372.59'),
        )
        self.assertEqual(
            MonthlyEntry.objects.get(item=nu_item, month=datetime.date(2027, 3, 1)).amount,
            Decimal('186.55'),
        )
        self.assertEqual(
            MonthlyEntry.objects.get(item=nu_item, month=datetime.date(2027, 6, 1)).amount,
            Decimal('76.16'),
        )

        mp_item = MonthlyPlanItem.objects.get(
            household=self.household, name='Cartão Mercado Pago'
        )
        mp_dec = MonthlyEntry.objects.get(item=mp_item, month=datetime.date(2026, 12, 1))
        self.assertEqual(mp_dec.amount, Decimal('453.27'))
        self.assertTrue(mp_dec.is_paid)
        self.assertEqual(
            MonthlyEntry.objects.get(item=mp_item, month=datetime.date(2027, 1, 1)).amount,
            Decimal('375.44'),
        )
        self.assertEqual(
            MonthlyEntry.objects.get(item=mp_item, month=datetime.date(2027, 2, 1)).amount,
            Decimal('246.19'),
        )
        self.assertEqual(
            MonthlyEntry.objects.get(item=mp_item, month=datetime.date(2027, 7, 1)).amount,
            Decimal('24.91'),
        )

    def test_inter_installment_projection_and_early_paid_bill_recovery(self):
        inter_client = FakeCardClient(
            accounts=[
                checking_account('in-chk', name='BANCO INTER S.A.'),
                card_account(
                    'in-card',
                    name='GOLD',
                    balance=2464.74,
                    balance_due_date='2026-12-12T00:00:00.000Z',
                ),
            ],
            bills_by_account={
                'in-card': [
                    {
                        'id': 'in-bill-dec',
                        'dueDate': '2026-12-12T00:00:00.000Z',
                        'totalAmount': -20.26,
                        'payments': [],
                    },
                    {
                        'id': 'in-bill-nov',
                        'dueDate': '2026-11-12T00:00:00.000Z',
                        'totalAmount': 3086.25,
                        'payments': [
                            {
                                'valueType': 'OTHER_PAYMENT',
                                'paymentDate': '2026-12-04T00:00:00.000Z',
                                'amount': 963.85,
                            },
                            {
                                'valueType': 'FULL_PAYMENT',
                                'paymentDate': '2026-11-12T00:00:00.000Z',
                                'amount': 3086.25,
                            },
                        ],
                    },
                ]
            },
            transactions_by_account={
                'in-card': [
                    # Dec bill debits (1277.96) + refunds (-216.93, -143.47) -> 917.56
                    {
                        'id': 'in-dec-inst-1',
                        'amount': 103.70,
                        'description': 'Compra A 1/10',
                        'creditCardMetadata': {
                            'billId': 'in-bill-dec',
                            'billForecastDate': '2026-12',
                            'installmentNumber': 1,
                            'totalInstallments': 10,
                        },
                    },
                    {
                        'id': 'in-dec-inst-2',
                        'amount': 105.80,
                        'description': 'Compra B 1/6',
                        'creditCardMetadata': {
                            'billId': 'in-bill-dec',
                            'billForecastDate': '2026-12',
                            'installmentNumber': 1,
                            'totalInstallments': 6,
                        },
                    },
                    {
                        'id': 'in-dec-spot',
                        'amount': 1068.46,
                        'description': 'Avista',
                        'creditCardMetadata': {
                            'billId': 'in-bill-dec',
                            'billForecastDate': '2026-12',
                        },
                    },
                    {
                        'id': 'in-dec-refund-1',
                        'amount': -216.93,
                        'category': 'Pharmacy',
                        'description': 'Estorno farmacia',
                        'creditCardMetadata': {'billId': 'in-bill-dec'},
                    },
                    {
                        'id': 'in-dec-refund-2',
                        'amount': -143.47,
                        'category': 'Pharmacy',
                        'description': 'Estorno farmacia 2',
                        'creditCardMetadata': {'billId': 'in-bill-dec'},
                    },
                    # Bill payments in in-bill-dec must be excluded from recovered total
                    {
                        'id': 'in-dec-pay-1',
                        'amount': -963.85,
                        'category': 'Shopping',
                        'description': 'Pagamento parcial',
                        'creditCardMetadata': {'billId': 'in-bill-dec'},
                    },
                    {
                        'id': 'in-dec-pay-2',
                        'amount': -3086.25,
                        'category': 'Shopping',
                        'description': 'Fatura anterior',
                        'creditCardMetadata': {'billId': 'in-bill-dec'},
                    },
                    # New Jan 2027 transactions (net +23.99 after -20.26 adjustment)
                    {
                        'id': 'in-jan-1',
                        'amount': 44.25,
                        'description': 'Streaming',
                        'creditCardMetadata': {'billForecastDate': '2027-01'},
                    },
                    {
                        'id': 'in-jan-adj',
                        'amount': -20.26,
                        'category': 'Income',
                        'description': 'Ajuste a credito',
                        'creditCardMetadata': {'billForecastDate': '2027-01'},
                    },
                ]
            },
        )
        itau_client = FakeCardClient(
            accounts=[
                card_account(
                    'it-card',
                    name='Itaú Click Múltiplo MC Plat',
                    balance=0,
                    balance_due_date='2026-12-10T00:00:00.000Z',
                )
            ],
            bills_by_account={
                'it-card': [
                    {
                        'id': 'it-bill-dec',
                        'dueDate': '2026-12-10T00:00:00.000Z',
                        'totalAmount': 0,
                        'payments': [],
                    },
                    {
                        'id': 'it-bill-nov',
                        'dueDate': '2026-11-10T00:00:00.000Z',
                        'totalAmount': 36.65,
                        'payments': [
                            {
                                'valueType': 'OTHER_PAYMENT',
                                'paymentDate': '2026-11-08T00:00:00.000Z',
                                'amount': 36.65,
                            }
                        ],
                    },
                ]
            },
            transactions_by_account={
                'it-card': [
                    # Only payment credit -> Dez stays 0.00
                    {
                        'id': 'it-dec-pay',
                        'amount': -36.65,
                        'category': 'Transfers',
                        'description': 'PAGAMENTO',
                        'creditCardMetadata': {'billId': 'it-bill-dec'},
                    }
                ]
            },
        )

        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=inter_client,
            item_id='sched-inter',
            reference_month=self.ref_dec14,
        )
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=itau_client,
            item_id='sched-itau',
            reference_month=self.ref_dec14,
        )

        inter_item = MonthlyPlanItem.objects.get(
            household=self.household, name='Cartão Inter (GOLD)'
        )
        inter_dec = MonthlyEntry.objects.get(
            item=inter_item, month=datetime.date(2026, 12, 1)
        )
        self.assertEqual(inter_dec.amount, Decimal('917.56'))
        self.assertTrue(inter_dec.is_paid)

        # Jan = 23.99 (2027-01 net) + 103.70 + 105.80 = 233.49
        self.assertEqual(
            MonthlyEntry.objects.get(item=inter_item, month=datetime.date(2027, 1, 1)).amount,
            Decimal('233.49'),
        )
        # Fev..Mai = 103.70 + 105.80 = 209.50
        self.assertEqual(
            MonthlyEntry.objects.get(item=inter_item, month=datetime.date(2027, 2, 1)).amount,
            Decimal('209.50'),
        )
        self.assertEqual(
            MonthlyEntry.objects.get(item=inter_item, month=datetime.date(2027, 5, 1)).amount,
            Decimal('209.50'),
        )
        # Jun..Set = 103.70
        self.assertEqual(
            MonthlyEntry.objects.get(item=inter_item, month=datetime.date(2027, 6, 1)).amount,
            Decimal('103.70'),
        )
        self.assertEqual(
            MonthlyEntry.objects.get(item=inter_item, month=datetime.date(2027, 9, 1)).amount,
            Decimal('103.70'),
        )
        self.assertFalse(
            MonthlyEntry.objects.filter(
                item=inter_item, month=datetime.date(2027, 10, 1)
            ).exists()
        )

        itau_item = MonthlyPlanItem.objects.get(
            household=self.household, name='Cartão Itaú Click Múltiplo MC Plat'
        )
        itau_dec = MonthlyEntry.objects.get(
            item=itau_item, month=datetime.date(2026, 12, 1)
        )
        self.assertEqual(itau_dec.amount, Decimal('0.00'))
        self.assertTrue(itau_dec.is_paid)

        # Statement charges synced and bill-payment credits excluded
        inter_dec_charges = CardStatementCharge.objects.filter(
            household=self.household,
            item=inter_item,
            bill_month=datetime.date(2026, 12, 1),
        )
        self.assertEqual(inter_dec_charges.count(), 5)
        self.assertFalse(
            inter_dec_charges.filter(external_id__in=['in-dec-pay-1', 'in-dec-pay-2']).exists()
        )
        inter_feb_proj = CardStatementCharge.objects.filter(
            household=self.household,
            item=inter_item,
            bill_month=datetime.date(2027, 2, 1),
        )
        self.assertEqual(inter_feb_proj.count(), 2)
        self.assertTrue(all(c.is_projected for c in inter_feb_proj))
        proj_insts = {
            c.description: c.installment_short for c in inter_feb_proj
        }
        self.assertEqual(proj_insts['Compra A 1/10'], '3/10')
        self.assertEqual(proj_insts['Compra B 1/6'], '3/6')

        # Re-syncing is idempotent (no duplicate charges)
        before_count = CardStatementCharge.objects.filter(item=inter_item).count()
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=inter_client,
            item_id='sched-inter',
            reference_month=self.ref_dec14,
        )
        self.assertEqual(
            CardStatementCharge.objects.filter(item=inter_item).count(),
            before_count,
        )

    def test_usd_charges_store_brl_and_project_recurring_at_six_reais(self):
        client = FakeCardClient(
            accounts=[
                checking_account('usd-chk', name='BANCO INTER S.A.'),
                card_account(
                    'usd-card',
                    name='GOLD',
                    balance=0,
                    balance_due_date='2026-12-12T00:00:00.000Z',
                ),
            ],
            bills_by_account={
                'usd-card': [
                    {
                        'id': 'usd-bill-dec',
                        'dueDate': '2026-12-12T00:00:00.000Z',
                        'totalAmount': 0,
                        'payments': [],
                    },
                    {
                        'id': 'usd-bill-nov',
                        'dueDate': '2026-11-12T00:00:00.000Z',
                        'totalAmount': 30.47,
                        'payments': [
                            {'valueType': 'FULL_PAYMENT', 'amount': 30.47}
                        ],
                    },
                    {
                        'id': 'usd-bill-oct',
                        'dueDate': '2026-10-12T00:00:00.000Z',
                        'totalAmount': 29.62,
                        'payments': [
                            {'valueType': 'FULL_PAYMENT', 'amount': 29.62}
                        ],
                    },
                ]
            },
            transactions_by_account={
                'usd-card': [
                    {
                        'id': 'ctb-oct-1',
                        'date': '2026-10-03T00:00:00.000Z',
                        'currencyCode': 'USD',
                        'amount': 5.40,
                        'amountInAccountCurrency': 29.62,
                        'description': 'contabo payment munchen deu',
                        'creditCardMetadata': {'billId': 'usd-bill-oct'},
                    },
                    {
                        'id': 'ctb-nov',
                        'date': '2026-10-30T00:00:00.000Z',
                        'currencyCode': 'USD',
                        'amount': 5.40,
                        'amountInAccountCurrency': 30.47,
                        'description': 'contabo payment munchen deu',
                        'creditCardMetadata': {'billId': 'usd-bill-nov'},
                    },
                    {
                        'id': 'ctb-dec',
                        'date': '2026-11-29T00:00:00.000Z',
                        'currencyCode': 'USD',
                        'amount': 5.40,
                        'amountInAccountCurrency': 31.43,
                        'description': 'contabo payment munchen deu',
                        'creditCardMetadata': {'billId': 'usd-bill-dec'},
                    },
                ]
            },
        )

        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=client,
            item_id='usd-contabo-item',
            reference_month=datetime.date(2026, 12, 15),
        )

        inter_item = MonthlyPlanItem.objects.get(
            household=self.household, name='Cartão Inter (GOLD)'
        )
        # Recovered Dec bill uses amountInAccountCurrency BRL (31.43), not 5.40 USD
        dec_entry = MonthlyEntry.objects.get(item=inter_item, month=datetime.date(2026, 12, 1))
        self.assertEqual(dec_entry.amount, Decimal('31.43'))
        self.assertTrue(dec_entry.is_paid)

        dec_charge = CardStatementCharge.objects.get(
            item=inter_item, external_id='ctb-dec'
        )
        self.assertEqual(dec_charge.amount, Decimal('31.43'))
        self.assertEqual(dec_charge.original_currency, 'USD')
        self.assertEqual(dec_charge.original_amount, Decimal('5.40'))

        rule = CardRecurringRule.objects.get(
            household=self.household,
            item=inter_item,
            match_pattern='contabo payment munchen deu',
        )
        self.assertEqual(rule.currency_code, 'USD')
        self.assertEqual(rule.foreign_amount, Decimal('5.40'))
        # Forecast uses fixed R$ 6.00/USD -> 5.40 * 6.00 = 32.40
        self.assertEqual(rule.expected_amount, Decimal('32.40'))

        jan_fc = CardStatementCharge.objects.get(
            item=inter_item,
            bill_month=datetime.date(2027, 1, 1),
            recurring_rule=rule,
        )
        self.assertEqual(jan_fc.amount, Decimal('32.40'))
        self.assertEqual(jan_fc.original_currency, 'USD')
        self.assertEqual(jan_fc.original_amount, Decimal('5.40'))
        # Option A: MonthlyEntry stays pure (only real bills/installments), forecast stays separate
        self.assertFalse(
            MonthlyEntry.objects.filter(
                item=inter_item, month=datetime.date(2027, 1, 1)
            ).exists()
        )

    def test_sync_extracts_closing_day_and_anchors_shifted_installment(self):
        client = FakeCardClient(
            accounts=[
                card_account(
                    'acc-anchor-1',
                    name='gold',
                    marketing_name='Nubank',
                    balance=1500.00,
                    balance_due_date='2026-12-11T00:00:00.000Z',
                )
            ],
            bills_by_account={
                'acc-anchor-1': [
                    {
                        'id': 'bill-dec-nu',
                        'dueDate': '2026-12-11T00:00:00.000Z',
                        'billClosingDate': '2026-12-04T00:00:00.000Z',
                        'totalAmount': 76.23,
                    }
                ]
            },
            transactions_by_account={
                'acc-anchor-1': [
                    {
                        'id': 'hubla-9',
                        'date': '2026-11-04T00:00:00.000Z',
                        'amount': 76.23,
                        'description': 'HUBLA  *PYCODEBR 9/10',
                        'creditCardMetadata': {
                            'billId': 'bill-dec-nu',
                            'billForecastDate': '2027-01',
                            'installmentNumber': 9,
                            'totalInstallments': 10,
                        },
                    },
                    {
                        'id': 'hubla-10',
                        'date': '2027-01-27T00:00:00.000Z',
                        'amount': 76.23,
                        'description': 'HUBLA  *PYCODEBR 10/10',
                        'creditCardMetadata': {
                            'billId': None,
                            'billForecastDate': '2027-02',
                            'installmentNumber': 10,
                            'totalInstallments': 10,
                        },
                    },
                ]
            },
        )
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=client,
            item_id='anchor-hubla-item',
            reference_month=datetime.date(2026, 12, 19),
        )
        plan_item = MonthlyPlanItem.objects.get(
            household=self.household, name='Cartão Nubank'
        )
        self.assertEqual(plan_item.closing_day, 4)
        self.assertEqual(plan_item.best_purchase_day, 5)

        # HUBLA 9/10 stays in 2026-12 (anchored by billId)
        c9 = CardStatementCharge.objects.get(item=plan_item, external_id='hubla-9')
        self.assertEqual(c9.bill_month, datetime.date(2026, 12, 1))
        # HUBLA 10/10 moves from shifted 2027-02 -> 2027-01 (no gap, no double-count)
        c10 = CardStatementCharge.objects.get(item=plan_item, external_id='hubla-10')
        self.assertEqual(c10.bill_month, datetime.date(2027, 1, 1))
        self.assertEqual(
            MonthlyEntry.objects.get(item=plan_item, month=datetime.date(2027, 1, 1)).amount,
            Decimal('76.23'),
        )
        self.assertFalse(
            MonthlyEntry.objects.filter(
                item=plan_item, month=datetime.date(2027, 2, 1)
            ).exists()
        )

    def test_sync_updates_credit_limits_and_pluggy_webhook_endpoint(self):
        client_v1 = FakeCardClient(
            accounts=[
                card_account(
                    'acc-limit-1',
                    name='GOLD',
                    marketing_name='Inter',
                    balance=2464.74,
                    balance_due_date='2027-01-12T00:00:00.000Z',
                    credit_limit=5000.00,
                    available_credit_limit=2535.26,
                )
            ],
            bills_by_account={'acc-limit-1': []},
            transactions_by_account={'acc-limit-1': []},
        )
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=client_v1,
            item_id='webhook-limit-item',
            reference_month=datetime.date(2026, 12, 15),
        )
        plan_item = MonthlyPlanItem.objects.get(
            household=self.household, name='Cartão Inter'
        )
        self.assertEqual(plan_item.credit_limit, Decimal('5000.00'))
        self.assertEqual(plan_item.available_credit_limit, Decimal('2535.26'))
        self.assertIsNotNone(plan_item.limit_updated_at)

        # Missing secret -> 503
        with mock.patch.dict(os.environ, {'PLUGGY_WEBHOOK_SECRET': ''}, clear=False):
            resp_503 = self.client.post(
                '/openfinance/webhooks/pluggy/',
                data=json.dumps({'event': 'item/updated', 'itemId': 'webhook-limit-item'}),
                content_type='application/json',
            )
            self.assertEqual(resp_503.status_code, 503)

        # Wrong secret / ignored / unknown / synced
        client_v2 = FakeCardClient(
            accounts=[
                card_account(
                    'acc-limit-1',
                    name='GOLD',
                    marketing_name='Inter',
                    balance=2600.00,
                    balance_due_date='2027-01-12T00:00:00.000Z',
                    credit_limit=5000.00,
                    available_credit_limit=2400.00,
                )
            ],
            bills_by_account={'acc-limit-1': []},
            transactions_by_account={'acc-limit-1': []},
        )
        client_v3 = FakeCardClient(
            accounts=[
                card_account(
                    'acc-limit-1',
                    name='GOLD',
                    marketing_name='Inter',
                    balance=2650.00,
                    balance_due_date='2027-01-12T00:00:00.000Z',
                    credit_limit=5000.00,
                    available_credit_limit=2350.00,
                )
            ],
            bills_by_account={'acc-limit-1': []},
            transactions_by_account={'acc-limit-1': []},
        )
        with (
            mock.patch.dict(os.environ, {'PLUGGY_WEBHOOK_SECRET': 'top-secret'}, clear=False),
            mock.patch.object(PluggyWebhookView, 'client_factory', staticmethod(lambda _p: client_v2)),
        ):
            bad_resp = self.client.post(
                '/openfinance/webhooks/pluggy/?secret=wrong',
                data=json.dumps({'event': 'item/updated', 'itemId': 'webhook-limit-item'}),
                content_type='application/json',
            )
            self.assertEqual(bad_resp.status_code, 403)

            ignored_resp = self.client.post(
                '/openfinance/webhooks/pluggy/?secret=top-secret',
                data=json.dumps({'event': 'connector/status_updated', 'itemId': 'webhook-limit-item'}),
                content_type='application/json',
            )
            self.assertEqual(ignored_resp.status_code, 200)
            self.assertEqual(ignored_resp.json()['status'], 'ignored')

            unknown_resp = self.client.post(
                '/openfinance/webhooks/pluggy/?secret=top-secret',
                data=json.dumps({'event': 'item/updated', 'itemId': 'missing-item'}),
                content_type='application/json',
            )
            self.assertEqual(unknown_resp.status_code, 200)
            self.assertEqual(unknown_resp.json()['status'], 'unknown_item')

            ok_resp = self.client.post(
                '/openfinance/webhooks/pluggy/?secret=top-secret',
                data=json.dumps({'event': 'item/updated', 'itemId': 'webhook-limit-item'}),
                content_type='application/json',
            )
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.json()['status'], 'synced')
            plan_item.refresh_from_db()
            self.assertEqual(plan_item.available_credit_limit, Decimal('2400.00'))

        with (
            mock.patch.dict(os.environ, {'PLUGGY_WEBHOOK_SECRET': 'top-secret'}, clear=False),
            mock.patch.object(PluggyWebhookView, 'client_factory', staticmethod(lambda _p: client_v3)),
        ):
            tx_resp = self.client.post(
                '/openfinance/webhooks/pluggy/',
                data=json.dumps({'event': 'transactions/created', 'itemId': 'webhook-limit-item'}),
                content_type='application/json',
                HTTP_X_PLUGGY_WEBHOOK_SECRET='top-secret',
            )
            self.assertEqual(tx_resp.status_code, 200)
            self.assertEqual(tx_resp.json()['status'], 'synced')
            plan_item.refresh_from_db()
            self.assertEqual(plan_item.available_credit_limit, Decimal('2350.00'))

    def test_sync_adopts_unlinked_manual_card_and_preserves_custom_name(self):
        spouse_owner = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SPOUSE
        )
        manual_card = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=spouse_owner,
            name='Cartão Ericka Nubank',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=10,
            default_amount=Decimal('500.00'),
            start_month=datetime.date(2026, 9, 1),
        )
        paid_time = timezone.now()
        MonthlyEntry.objects.create(
            household=self.household,
            item=manual_card,
            month=datetime.date(2026, 12, 1),
            amount=Decimal('1900.00'),
            is_paid=True,
            paid_at=paid_time,
        )

        client = FakeCardClient(
            accounts=[
                checking_account('nu-spouse-chk', name='Nu Pagamentos S.A.'),
                card_account(
                    'nu-spouse-card',
                    name='gold',
                    balance=1200.00,
                    balance_due_date='2027-01-10T00:00:00.000Z',
                    credit_limit=8000.00,
                    available_credit_limit=6800.00,
                ),
            ],
            bills_by_account={
                'nu-spouse-card': [
                    {
                        'id': 'nu-spouse-dec',
                        'dueDate': '2026-12-10T00:00:00.000Z',
                        'totalAmount': 1900.00,
                        'payments': [],
                    }
                ]
            },
        )

        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=client,
            item_id='spouse-nu-adopt-1',
            owner_profile=PluggyItem.PROFILE_SPOUSE,
            reference_month=datetime.date(2026, 12, 19),
        )
        # Second sync must also keep the custom name intact
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=client,
            item_id='spouse-nu-adopt-1',
            owner_profile=PluggyItem.PROFILE_SPOUSE,
            reference_month=datetime.date(2026, 12, 19),
        )

        self.assertEqual(
            MonthlyPlanItem.objects.filter(
                household=self.household,
                financial_owner=spouse_owner,
                debt_type=MonthlyPlanItem.CARD,
            ).count(),
            1,
        )
        manual_card.refresh_from_db()
        self.assertIsNotNone(manual_card.pluggy_account_link_id)
        self.assertEqual(manual_card.name, 'Cartão Ericka Nubank')
        self.assertEqual(manual_card.default_amount, Decimal('0.00'))
        self.assertEqual(manual_card.credit_limit, Decimal('8000.00'))
        self.assertEqual(manual_card.available_credit_limit, Decimal('6800.00'))
        dec_entry = MonthlyEntry.objects.get(
            household=self.household,
            item=manual_card,
            month=datetime.date(2026, 12, 1),
        )
        self.assertTrue(dec_entry.is_paid)

    def test_sync_does_not_adopt_ambiguous_or_other_owner_or_household_cards(self):
        spouse_owner = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SPOUSE
        )
        self_owner = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        # Two unlinked Nubank cards for spouse -> ambiguous, adopt neither
        MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=spouse_owner,
            name='Cartão Ericka Nubank 1',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=10,
            default_amount=Decimal('100.00'),
            start_month=datetime.date(2026, 9, 1),
        )
        MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=spouse_owner,
            name='Cartão Ericka Nubank 2',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=10,
            default_amount=Decimal('200.00'),
            start_month=datetime.date(2026, 9, 1),
        )
        # Single unlinked Inter card for SELF -> must NOT be adopted by SPOUSE sync
        self_inter = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self_owner,
            name='Cartão Meu Inter',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=12,
            default_amount=Decimal('300.00'),
            start_month=datetime.date(2026, 9, 1),
        )
        # Single unlinked Inter card in OTHER household -> must NOT be adopted
        other_user = User.objects.create_user(
            email='other-adopt@example.com', password='strong-password-123'
        )
        other_household = ensure_household_for_user(other_user)
        other_spouse = FinancialOwner.objects.get(
            household=other_household, type=FinancialOwner.SPOUSE
        )
        other_inter = MonthlyPlanItem.objects.create(
            household=other_household,
            created_by=other_user,
            financial_owner=other_spouse,
            name='Cartão Outro Inter',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=10,
            default_amount=Decimal('400.00'),
            start_month=datetime.date(2026, 9, 1),
        )

        nu_client = FakeCardClient(
            accounts=[
                checking_account('nu-amb-chk', name='Nu Pagamentos S.A.'),
                card_account('nu-amb-card', name='gold', balance=150.00),
            ]
        )
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=nu_client,
            item_id='spouse-nu-ambig',
            owner_profile=PluggyItem.PROFILE_SPOUSE,
            reference_month=datetime.date(2026, 12, 19),
        )
        self.assertEqual(
            MonthlyPlanItem.objects.filter(
                household=self.household,
                financial_owner=spouse_owner,
                debt_type=MonthlyPlanItem.CARD,
            ).count(),
            3,
        )

        inter_client = FakeCardClient(
            accounts=[
                checking_account('inter-iso-chk', name='BANCO INTER'),
                card_account('inter-iso-card', name='GOLD', balance=250.00),
            ]
        )
        sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=inter_client,
            item_id='spouse-inter-iso',
            owner_profile=PluggyItem.PROFILE_SPOUSE,
            reference_month=datetime.date(2026, 12, 19),
        )
        self_inter.refresh_from_db()
        other_inter.refresh_from_db()
        self.assertIsNone(self_inter.pluggy_account_link_id)
        self.assertIsNone(other_inter.pluggy_account_link_id)

    def test_sync_persists_signed_bank_balances_without_touching_cards(self):
        from openfinance.card_sync import sync_household_bank_balances

        client = FakeCardClient(
            item={'id': 'self-bal-item', 'connector': {'id': 200, 'name': 'Inter'}, 'status': 'UPDATED'},
            accounts=[
                {
                    'id': 'bank-chk-pos',
                    'type': 'BANK',
                    'subtype': 'CHECKING_ACCOUNT',
                    'name': 'BANCO INTER',
                    'balance': 1234.56,
                },
                {
                    'id': 'bank-sav-zero',
                    'type': 'BANK',
                    'subtype': 'SAVINGS_ACCOUNT',
                    'name': 'BANCO INTER',
                    'balance': 0,
                },
                {
                    'id': 'bank-chk-neg',
                    'type': 'BANK',
                    'subtype': 'CHECKING_ACCOUNT',
                    'name': 'Itaú',
                    'balance': -42.15,
                },
                card_account('card-ignore', name='GOLD', balance=999.99),
            ],
            bills_by_account={'card-ignore': []},
            transactions_by_account={'card-ignore': []},
        )
        res = sync_item_cards_to_planner(
            household=self.household,
            user=self.user,
            client=client,
            item_id='self-bal-item',
            owner_profile=PluggyItem.PROFILE_SELF,
            reference_month=datetime.date(2026, 12, 25),
        )
        self.assertEqual(res['bank_accounts_synced'], 3)
        pos_link = PluggyAccountLink.objects.get(
            household=self.household, pluggy_account_id='bank-chk-pos'
        )
        zero_link = PluggyAccountLink.objects.get(
            household=self.household, pluggy_account_id='bank-sav-zero'
        )
        neg_link = PluggyAccountLink.objects.get(
            household=self.household, pluggy_account_id='bank-chk-neg'
        )
        card_link = PluggyAccountLink.objects.get(
            household=self.household, pluggy_account_id='card-ignore'
        )
        self.assertEqual(pos_link.synced_balance, Decimal('1234.56'))
        self.assertIsNotNone(pos_link.balance_updated_at)
        self.assertEqual(zero_link.synced_balance, Decimal('0.00'))
        self.assertEqual(neg_link.synced_balance, Decimal('-42.15'))
        self.assertIsNone(card_link.synced_balance)

        # Fast balance-only sync updates bank balances without calling /bills or /transactions
        client._accounts[0]['balance'] = 1500.25
        client.credit_card_bills = mock.Mock(side_effect=AssertionError('must not fetch bills'))
        client.transactions = mock.Mock(side_effect=AssertionError('must not fetch transactions'))
        fast_res = sync_household_bank_balances(
            household=self.household,
            user=self.user,
            client_factory=lambda _p: client,
        )
        self.assertEqual(fast_res['bank_accounts_synced'], 3)
        self.assertEqual(fast_res['errors'], [])
        pos_link.refresh_from_db()
        self.assertEqual(pos_link.synced_balance, Decimal('1500.25'))
