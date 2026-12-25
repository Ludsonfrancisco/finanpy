import os
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import path
from rest_framework.test import APIClient

from api.models import DeviceSession
from api.planner_views import (
    PlannerBalancesApiView,
    PlannerCardsApiView,
    PlannerEntryAmountApiView,
    PlannerEntryPaidApiView,
    PlannerItemDetailApiView,
    PlannerItemsApiView,
    PlannerProjectionApiView,
    PlannerSummaryApiView,
)
from api.tokens import issue_session
from households.models import FinancialOwner
from households.services import ensure_household_for_user
from planner.models import MonthlyEntry, MonthlyPlanItem

User = get_user_model()

urlpatterns = [
    path(
        'api/planner/summary/',
        PlannerSummaryApiView.as_view(),
        name='planner-api-summary',
    ),
    path(
        'api/planner/balances/',
        PlannerBalancesApiView.as_view(),
        name='planner-api-balances',
    ),
    path(
        'api/planner/items/',
        PlannerItemsApiView.as_view(),
        name='planner-api-items',
    ),
    path(
        'api/planner/items/<int:item_id>/',
        PlannerItemDetailApiView.as_view(),
        name='planner-api-item-detail',
    ),
    path(
        'api/planner/projection/',
        PlannerProjectionApiView.as_view(),
        name='planner-api-projection',
    ),
    path(
        'api/planner/cards/',
        PlannerCardsApiView.as_view(),
        name='planner-api-cards',
    ),
    path(
        'api/planner/entries/<int:item_id>/<str:month_key>/paid/',
        PlannerEntryPaidApiView.as_view(),
        name='planner-api-entry-paid',
    ),
    path(
        'api/planner/entries/<int:item_id>/<str:month_key>/amount/',
        PlannerEntryAmountApiView.as_view(),
        name='planner-api-entry-amount',
    ),
]


@override_settings(ROOT_URLCONF='api.tests_planner_api')
class PlannerApiTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()

        self.user_a = User.objects.create_user(
            email='household-a@example.com',
            password='synthetic-password-1',
        )
        self.household_a = ensure_household_for_user(self.user_a)
        self.owner_a_self = FinancialOwner.objects.get(
            household=self.household_a,
            type=FinancialOwner.SELF,
        )
        self.owner_a_spouse = FinancialOwner.objects.get(
            household=self.household_a,
            type=FinancialOwner.SPOUSE,
        )
        self.owner_a_shared = FinancialOwner.objects.get(
            household=self.household_a,
            type=FinancialOwner.SHARED,
        )

        self.user_b = User.objects.create_user(
            email='household-b@example.com',
            password='synthetic-password-2',
        )
        self.household_b = ensure_household_for_user(self.user_b)
        self.owner_b_self = FinancialOwner.objects.get(
            household=self.household_b,
            type=FinancialOwner.SELF,
        )

        self.tokens_a = issue_session(
            user=self.user_a,
            household=self.household_a,
            default_owner=self.owner_a_self,
            platform=DeviceSession.ANDROID,
            name='Pixel Teste A',
        )
        self.tokens_b = issue_session(
            user=self.user_b,
            household=self.household_b,
            default_owner=self.owner_b_self,
            platform=DeviceSession.IOS,
            name='iPhone Teste B',
        )

        self.income_item = self._create_item(
            household=self.household_a,
            user=self.user_a,
            owner=self.owner_a_self,
            name='Salário Principal',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.INCOME_FIXED,
            default_amount=Decimal('10000.00'),
            due_day=5,
        )
        self.card_item = self._create_item(
            household=self.household_a,
            user=self.user_a,
            owner=self.owner_a_self,
            name='Cartão Nubank',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            default_amount=Decimal('1200.00'),
            due_day=10,
        )
        self.installment_item = self._create_item(
            household=self.household_a,
            user=self.user_a,
            owner=self.owner_a_spouse,
            name='Notebook 10x',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.INSTALLMENT,
            default_amount=Decimal('450.00'),
            due_day=15,
            start_month=date(2026, 2, 1),
            total_installments=10,
            starting_installment=1,
        )
        self.fixed_item = self._create_item(
            household=self.household_a,
            user=self.user_a,
            owner=self.owner_a_shared,
            name='Internet Fibra',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.FIXED,
            default_amount=Decimal('150.00'),
            due_day=20,
        )
        self.other_item = self._create_item(
            household=self.household_b,
            user=self.user_b,
            owner=self.owner_b_self,
            name='Aluguel Outro Lar',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.FIXED,
            default_amount=Decimal('2500.00'),
            due_day=5,
        )

        MonthlyEntry.objects.create(
            household=self.household_a,
            item=self.fixed_item,
            month=date(2026, 4, 1),
            is_paid=True,
        )

    @staticmethod
    def _create_item(
        *,
        household,
        user,
        owner,
        name,
        direction,
        debt_type,
        default_amount,
        due_day=None,
        start_month=date(2026, 1, 1),
        total_installments=None,
        starting_installment=1,
    ):
        item = MonthlyPlanItem(
            household=household,
            created_by=user,
            financial_owner=owner,
            name=name,
            direction=direction,
            debt_type=debt_type,
            default_amount=default_amount,
            due_day=due_day,
            start_month=start_month,
            total_installments=total_installments,
            starting_installment=starting_installment,
        )
        item.full_clean()
        item.save()
        return item

    def _auth_header(self, token: str) -> dict:
        return {'HTTP_AUTHORIZATION': f'Bearer {token}'}

    def test_unauthenticated_request_is_rejected(self):
        response = self.client.get('/api/planner/summary/?mes=2026-04')
        self.assertEqual(response.status_code, 401)

    def test_env_token_unset_never_opens_access(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('LAR_FINANCE_API_TOKEN', None)
            response = self.client.get(
                '/api/planner/summary/?mes=2026-04',
                **self._auth_header('synthetic-test-token-1'),
            )
        self.assertEqual(response.status_code, 401)

    def test_device_session_token_auth_and_summary(self):
        response = self.client.get(
            '/api/planner/summary/?mes=2026-04&owner=all',
            **self._auth_header(self.tokens_a.access_token),
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['month'], '2026-04')
        self.assertEqual(body['month_label'], 'Abril de 2026')
        self.assertEqual(body['income_total'], '10000.00')
        self.assertEqual(body['expenses_total'], '1800.00')
        self.assertEqual(body['paid_total'], '150.00')
        self.assertEqual(body['remaining_total'], '1650.00')
        self.assertEqual(body['surplus'], '8200.00')
        self.assertEqual(body['cards_total'], '1200.00')
        self.assertEqual(body['open_count'], 2)
        self.assertEqual(len(body['income_rows']), 1)
        self.assertEqual(len(body['expense_rows']), 3)
        self.assertTrue(len(body['breakdown']) >= 1)

    def test_env_api_token_auth_with_household_scoping(self):
        env_patch = {
            'LAR_FINANCE_API_TOKEN': 'synthetic-test-token-1',
            'LAR_FINANCE_HOUSEHOLD_ID': str(self.household_b.pk),
        }
        with patch.dict(os.environ, env_patch, clear=False):
            response = self.client.get(
                '/api/planner/summary/?mes=2026-04',
                **self._auth_header('synthetic-test-token-1'),
            )
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertEqual(body['expenses_total'], '2500.00')
            self.assertEqual(len(body['expense_rows']), 1)
            self.assertEqual(body['expense_rows'][0]['name'], 'Aluguel Outro Lar')

            # Device token for household A still works while env token is configured
            response_device = self.client.get(
                '/api/planner/summary/?mes=2026-04',
                **self._auth_header(self.tokens_a.access_token),
            )
            self.assertEqual(response_device.status_code, 200)
            self.assertEqual(response_device.json()['expenses_total'], '1800.00')

            # Invalid token is rejected with 401
            response_invalid = self.client.get(
                '/api/planner/summary/?mes=2026-04',
                **self._auth_header('synthetic-wrong-token-99'),
            )
            self.assertEqual(response_invalid.status_code, 401)

    def test_household_isolation_returns_404_across_households(self):
        headers_b = self._auth_header(self.tokens_b.access_token)

        detail_resp = self.client.get(
            f'/api/planner/items/{self.card_item.pk}/',
            **headers_b,
        )
        self.assertEqual(detail_resp.status_code, 404)

        paid_resp = self.client.post(
            f'/api/planner/entries/{self.card_item.pk}/2026-04/paid/',
            data={'is_paid': True},
            format='json',
            **headers_b,
        )
        self.assertEqual(paid_resp.status_code, 404)

        amount_resp = self.client.post(
            f'/api/planner/entries/{self.card_item.pk}/2026-04/amount/',
            data={'amount': '999.00'},
            format='json',
            **headers_b,
        )
        self.assertEqual(amount_resp.status_code, 404)

    def test_items_list_filters(self):
        headers_a = self._auth_header(self.tokens_a.access_token)

        resp = self.client.get(
            '/api/planner/items/?q=nubank&debt_type=card&owner=self&direction=expense&mes=2026-04',
            **headers_a,
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body['count'], 1)
        self.assertEqual(body['items'][0]['name'], 'Cartão Nubank')
        self.assertEqual(body['items'][0]['month_amount'], '1200.00')
        self.assertFalse(body['items'][0]['is_paid'])

    def test_create_item_with_deduplication_and_validation(self):
        headers_a = self._auth_header(self.tokens_a.access_token)

        # Create new item
        create_resp = self.client.post(
            '/api/planner/items/',
            data={
                'name': 'Academia Smart',
                'direction': 'expense',
                'debt_type': 'fixed',
                'default_amount': '139.90',
                'due_day': 8,
                'owner': 'self',
                'start_month': '2026-04',
                'paid_this_month': True,
            },
            format='json',
            **headers_a,
        )
        self.assertEqual(create_resp.status_code, 201)
        created = create_resp.json()
        self.assertFalse(created['deduplicated'])
        self.assertEqual(created['item']['default_amount'], '139.90')
        created_id = created['item']['id']
        self.assertTrue(
            MonthlyEntry.objects.filter(
                household=self.household_a,
                item_id=created_id,
                month=date(2026, 4, 1),
                is_paid=True,
            ).exists()
        )

        # Deduplication with normalized name (case + whitespace + accents)
        dup_resp = self.client.post(
            '/api/planner/items/',
            data={
                'name': '  academia   smárt ',
                'direction': 'expense',
                'debt_type': 'fixed',
                'default_amount': '150.00',
            },
            format='json',
            **headers_a,
        )
        self.assertEqual(dup_resp.status_code, 200)
        self.assertTrue(dup_resp.json()['deduplicated'])
        self.assertEqual(dup_resp.json()['item']['id'], created_id)

        # Negative amount rejected
        neg_resp = self.client.post(
            '/api/planner/items/',
            data={
                'name': 'Teste Negativo',
                'default_amount': '-10.00',
            },
            format='json',
            **headers_a,
        )
        self.assertEqual(neg_resp.status_code, 400)

        # Invalid decimal rejected
        bad_dec_resp = self.client.post(
            '/api/planner/items/',
            data={
                'name': 'Teste Invalido',
                'default_amount': 'abc',
            },
            format='json',
            **headers_a,
        )
        self.assertEqual(bad_dec_resp.status_code, 400)

    def test_item_detail_and_no_delete_endpoint(self):
        headers_a = self._auth_header(self.tokens_a.access_token)
        detail_resp = self.client.get(
            f'/api/planner/items/{self.fixed_item.pk}/',
            **headers_a,
        )
        self.assertEqual(detail_resp.status_code, 200)
        body = detail_resp.json()
        self.assertEqual(body['item']['id'], self.fixed_item.pk)
        self.assertEqual(len(body['entries']), 1)
        self.assertEqual(body['entries'][0]['month'], '2026-04')
        self.assertTrue(body['entries'][0]['is_paid'])

        # Non-destructive API: DELETE is never allowed
        delete_resp = self.client.delete(
            f'/api/planner/items/{self.fixed_item.pk}/',
            **headers_a,
        )
        self.assertEqual(delete_resp.status_code, 405)

    def test_projection_and_cards_endpoints(self):
        headers_a = self._auth_header(self.tokens_a.access_token)

        proj_resp = self.client.get(
            '/api/planner/projection/?mes=2026-04&meses=6&owner=all',
            **headers_a,
        )
        self.assertEqual(proj_resp.status_code, 200)
        proj = proj_resp.json()
        self.assertEqual(proj['start_month'], '2026-04')
        self.assertEqual(proj['months_count'], 6)
        self.assertEqual(len(proj['months']), 6)
        self.assertEqual(proj['totals']['incomes'][0], '10000.00')
        self.assertEqual(proj['totals']['expenses'][0], '1800.00')
        self.assertEqual(len(proj['expense_matrix']), 3)

        cards_resp = self.client.get(
            '/api/planner/cards/?mes=2026-04&owner=all',
            **headers_a,
        )
        self.assertEqual(cards_resp.status_code, 200)
        cards = cards_resp.json()
        self.assertEqual(cards['cards_current_total'], '1200.00')
        self.assertEqual(cards['cards_future_total'], '6000.00')
        self.assertIn(self.owner_a_self.name, cards['cards_by_owner'])
        self.assertEqual(len(cards['other_debts']), 1)
        self.assertEqual(cards['other_debts'][0]['installment_current'], 3)
        self.assertEqual(cards['other_debts'][0]['installment_total'], 10)

    def test_mark_paid_and_update_amount(self):
        headers_a = self._auth_header(self.tokens_a.access_token)

        paid_true = self.client.post(
            f'/api/planner/entries/{self.card_item.pk}/2026-04/paid/',
            data={'is_paid': True},
            format='json',
            **headers_a,
        )
        self.assertEqual(paid_true.status_code, 200)
        self.assertTrue(paid_true.json()['is_paid'])
        self.assertEqual(paid_true.json()['paid_total'], '1350.00')

        paid_false = self.client.post(
            f'/api/planner/entries/{self.card_item.pk}/2026-04/paid/',
            data={'is_paid': False},
            format='json',
            **headers_a,
        )
        self.assertEqual(paid_false.status_code, 200)
        self.assertFalse(paid_false.json()['is_paid'])
        self.assertEqual(paid_false.json()['paid_total'], '150.00')

        amount_ok = self.client.post(
            f'/api/planner/entries/{self.card_item.pk}/2026-04/amount/',
            data={'amount': '650.00'},
            format='json',
            **headers_a,
        )
        self.assertEqual(amount_ok.status_code, 200)
        self.assertEqual(amount_ok.json()['amount'], '650.00')
        self.assertEqual(amount_ok.json()['expenses_total'], '1250.00')

        amount_bad = self.client.post(
            f'/api/planner/entries/{self.card_item.pk}/2026-04/amount/',
            data={'amount': '-5.00'},
            format='json',
            **headers_a,
        )
        self.assertEqual(amount_bad.status_code, 400)

    def test_balances_endpoint_and_summary_field_are_household_isolated(self):
        from django.utils import timezone

        from accounts.models import Account
        from openfinance.models import PluggyAccountLink, PluggyItem

        item_a = PluggyItem.objects.create(
            household=self.household_a,
            owner_profile=PluggyItem.PROFILE_SELF,
            item_id='api-item-a',
            connector_id=200,
            connector_name='Inter',
            status='UPDATED',
        )
        acc_a = Account.objects.create(
            user=self.user_a,
            household=self.household_a,
            financial_owner=self.owner_a_self,
            name='BANCO INTER — Conta corrente',
            type=Account.CHECKING,
        )
        PluggyAccountLink.objects.create(
            household=self.household_a,
            item=item_a,
            pluggy_account_id='api-bal-a',
            account=acc_a,
            pluggy_type='BANK',
            pluggy_subtype='CHECKING_ACCOUNT',
            synced_balance=Decimal('950.40'),
            balance_updated_at=timezone.now(),
        )
        item_b = PluggyItem.objects.create(
            household=self.household_b,
            owner_profile=PluggyItem.PROFILE_SELF,
            item_id='api-item-b',
            connector_id=201,
            connector_name='Nubank',
            status='UPDATED',
        )
        acc_b = Account.objects.create(
            user=self.user_b,
            household=self.household_b,
            financial_owner=self.owner_b_self,
            name='Nu Pagamentos — Conta corrente',
            type=Account.CHECKING,
        )
        PluggyAccountLink.objects.create(
            household=self.household_b,
            item=item_b,
            pluggy_account_id='api-bal-b',
            account=acc_b,
            pluggy_type='BANK',
            pluggy_subtype='CHECKING_ACCOUNT',
            synced_balance=Decimal('7777.00'),
            balance_updated_at=timezone.now(),
        )

        resp_a = self.client.get(
            '/api/planner/balances/',
            **self._auth_header(self.tokens_a.access_token),
        )
        self.assertEqual(resp_a.status_code, 200)
        body_a = resp_a.json()
        self.assertTrue(body_a['has_synced_balance'])
        self.assertEqual(body_a['total_balance'], '950.40')
        self.assertEqual(body_a['accounts_count'], 1)
        self.assertEqual(body_a['accounts'][0]['bank_name'], 'Inter')

        sum_a = self.client.get(
            '/api/planner/summary/?mes=2026-04',
            **self._auth_header(self.tokens_a.access_token),
        )
        self.assertEqual(sum_a.status_code, 200)
        self.assertEqual(sum_a.json()['bank_balance_total'], '950.40')
        self.assertEqual(sum_a.json()['bank_accounts_count'], 1)
