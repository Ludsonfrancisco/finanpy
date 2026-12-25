from datetime import date
from decimal import Decimal
from importlib import import_module
from unittest import mock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from accounts.models import Account
from households.models import FinancialOwner, Household
from households.services import ensure_household_for_user
from openfinance.models import PluggyAccountLink, PluggyItem
from planner.card_recurring import (
    detect_recurring_rules_for_card,
    reconcile_card_recurring_forecasts,
)
from planner.categorization import CANONICAL_CATEGORIES, resolve_charge_category
from planner.models import (
    CardCategoryRule,
    CardRecurringRule,
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
    first_bill_month_for_purchase,
)
from planner.services import (
    build_card_expenses_detail,
    build_cards_and_debts,
    build_categories_hub,
    build_month_snapshot,
    build_projection_matrix,
)

User = get_user_model()


class PlannerDomainTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='casal@example.com',
            password='strong-password-123',
        )
        self.household = ensure_household_for_user(self.user)
        self.owner_self = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        self.owner_spouse = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SPOUSE
        )
        self.owner_shared = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SHARED
        )

        self.other_user = User.objects.create_user(
            email='outro@example.com',
            password='strong-password-123',
        )
        self.other_household = ensure_household_for_user(self.other_user)
        self.other_owner = FinancialOwner.objects.get(
            household=self.other_household, type=FinancialOwner.SELF
        )

    def _make_item(self, **overrides):
        defaults = {
            'household': self.household,
            'created_by': self.user,
            'financial_owner': self.owner_shared,
            'name': 'Internet',
            'direction': MonthlyPlanItem.EXPENSE,
            'debt_type': MonthlyPlanItem.FIXED,
            'due_day': 10,
            'default_amount': Decimal('109.00'),
            'start_month': date(2026, 1, 1),
        }
        defaults.update(overrides)
        item = MonthlyPlanItem(**defaults)
        item.full_clean()
        item.save()
        return item

    def test_cross_household_owner_is_rejected(self):
        item = MonthlyPlanItem(
            household=self.household,
            created_by=self.user,
            financial_owner=self.other_owner,
            name='Invasor',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.FIXED,
            default_amount=Decimal('50.00'),
            start_month=date(2026, 1, 1),
        )
        with self.assertRaises(ValidationError) as ctx:
            item.full_clean()
        self.assertIn('financial_owner', ctx.exception.message_dict)

    def test_cross_household_entry_is_rejected(self):
        item = self._make_item(name='Luz')
        entry = MonthlyEntry(
            household=self.other_household,
            item=item,
            month=date(2026, 1, 1),
            amount=Decimal('200.00'),
        )
        with self.assertRaises(ValidationError) as ctx:
            entry.full_clean()
        self.assertIn('item', ctx.exception.message_dict)

    def test_installment_calculates_end_month_and_numbers(self):
        item = self._make_item(
            name='Metade do notebook',
            financial_owner=self.owner_self,
            debt_type=MonthlyPlanItem.INSTALLMENT,
            default_amount=Decimal('1200.00'),
            start_month=date(2025, 11, 15),
            total_installments=8,
            starting_installment=2,
        )
        # Normalizes start_month to 1st and computes end_month for 2/8..8/8 (Nov -> May)
        self.assertEqual(item.start_month, date(2025, 11, 1))
        self.assertEqual(item.end_month, date(2026, 5, 1))
        self.assertEqual(item.installment_number_for(date(2026, 1, 1)), (4, 8))
        self.assertEqual(item.installment_number_for(date(2026, 5, 1)), (8, 8))
        self.assertFalse(item.applies_to_month(date(2026, 6, 1)))

    def test_auto_percent_computes_exact_tithe_from_monthly_income(self):
        self._make_item(
            name='Salário',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.INCOME_FIXED,
            financial_owner=self.owner_self,
            default_amount=Decimal('8000.00'),
            start_month=date(2026, 1, 1),
        )
        self._make_item(
            name='Projeto Ride One',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.INCOME_EXTRA,
            financial_owner=self.owner_self,
            default_amount=Decimal('1000.00'),
            start_month=date(2026, 1, 1),
            end_month=date(2026, 4, 1),
        )
        self._make_item(
            name='Sistema Dmais',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.INCOME_EXTRA,
            financial_owner=self.owner_self,
            default_amount=Decimal('570.00'),
            start_month=date(2026, 1, 1),
        )
        self._make_item(
            name='Dízimo',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.AUTO_PERCENT,
            financial_owner=self.owner_shared,
            due_day=None,
            default_amount=Decimal('0.00'),
            percentage_of_income=Decimal('10.00'),
            start_month=date(2026, 1, 1),
        )

        jan = build_month_snapshot(household=self.household, month=date(2026, 1, 1))
        may = build_month_snapshot(household=self.household, month=date(2026, 5, 1))

        # Jan income = 9570.00 -> Dízimo = 957.00
        self.assertEqual(jan['income_total'], Decimal('9570.00'))
        self.assertEqual(jan['expenses_total'], Decimal('957.00'))
        self.assertEqual(jan['surplus'], Decimal('8613.00'))

        # May income = 8570.00 (Ride One ended in Apr) -> Dízimo = 857.00
        self.assertEqual(may['income_total'], Decimal('8570.00'))
        self.assertEqual(may['expenses_total'], Decimal('857.00'))

    def test_monthly_override_and_paid_status_update_snapshot_and_cards(self):
        card = self._make_item(
            name='Cartão Nubank',
            financial_owner=self.owner_self,
            debt_type=MonthlyPlanItem.CARD,
            due_day=10,
            default_amount=Decimal('0.00'),
            start_month=date(2026, 1, 1),
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=card,
            month=date(2026, 1, 1),
            amount=Decimal('1908.00'),
            is_paid=False,
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=card,
            month=date(2026, 2, 1),
            amount=Decimal('297.00'),
            is_paid=False,
        )
        luz = self._make_item(
            name='Acordo de luz',
            debt_type=MonthlyPlanItem.INSTALLMENT,
            due_day=5,
            default_amount=Decimal('650.00'),
            start_month=date(2026, 1, 1),
            total_installments=11,
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=luz,
            month=date(2026, 1, 1),
            is_paid=True,
        )

        snap = build_month_snapshot(household=self.household, month=date(2026, 1, 1))
        self.assertEqual(snap['expenses_total'], Decimal('2558.00'))
        self.assertEqual(snap['paid_total'], Decimal('650.00'))
        self.assertEqual(snap['remaining_total'], Decimal('1908.00'))
        self.assertEqual(snap['cards_total'], Decimal('1908.00'))

        cards_ctx = build_cards_and_debts(household=self.household, month=date(2026, 1, 1))
        self.assertEqual(cards_ctx['cards_current_total'], Decimal('1908.00'))
        self.assertEqual(cards_ctx['cards_future_total'], Decimal('297.00'))
        self.assertEqual(len(cards_ctx['other_debts']), 1)
        self.assertEqual(cards_ctx['other_debts'][0]['installment_current'], 1)
        self.assertEqual(cards_ctx['other_debts'][0]['installment_total'], 11)

        proj = build_projection_matrix(
            household=self.household,
            start_month=date(2026, 1, 1),
            months_count=3,
        )
        self.assertEqual(proj['totals_expenses'][0], Decimal('2558.00'))
        self.assertEqual(proj['totals_expenses'][1], Decimal('947.00'))


class PlannerViewsTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='familia@example.com',
            password='strong-password-123',
        )
        self.household = ensure_household_for_user(self.user)
        self.owner_self = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        self.owner_shared = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SHARED
        )

        self.other_user = User.objects.create_user(
            email='vizinho@example.com',
            password='strong-password-123',
        )
        self.other_household = ensure_household_for_user(self.other_user)
        self.other_owner = FinancialOwner.objects.get(
            household=self.other_household, type=FinancialOwner.SELF
        )

        self.item = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_shared,
            name='Acordo de luz',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.INSTALLMENT,
            due_day=5,
            default_amount=Decimal('650.00'),
            start_month=date(2026, 1, 1),
            end_month=date(2026, 11, 1),
            total_installments=11,
        )
        self.client.force_login(self.user)

    def test_unauthenticated_user_redirects_to_login(self):
        self.client.logout()
        response = self.client.get(reverse('planner:month'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response.url)

    def test_four_main_screens_render_with_warm_titanium_horizontal_nav(self):
        for route in (
            'planner:month',
            'planner:projection',
            'planner:cards',
            'planner:connections',
        ):
            with self.subTest(route=route):
                response = self.client.get(reverse(route), {'mes': '2026-01'})
                self.assertEqual(response.status_code, 200)
                html = response.content.decode('utf-8')
                self.assertIn('Lar Finance', html)
                self.assertIn('Mês atual', html)
                self.assertIn('Projeção', html)
                self.assertIn('Cartões e dívidas', html)
                self.assertIn('Conexões', html)
                self.assertNotRegex(html, r'(?i)\b(?:purple|violet)\b')
                if route == 'planner:month':
                    self.assertIn('data-preset-direction="income"', html)
                    self.assertIn('Nova entrada', html)
                if route == 'planner:connections':
                    self.assertIn('data-sync-form', html)

    def test_create_plan_item_and_mark_paid_this_month(self):
        response = self.client.post(
            reverse('planner:item_create'),
            {
                'direction': MonthlyPlanItem.EXPENSE,
                'name': 'Metade do notebook',
                'debt_type': MonthlyPlanItem.INSTALLMENT,
                'financial_owner': self.owner_self.pk,
                'due_day': 10,
                'default_amount': '1200.00',
                'total_installments': 8,
                'starting_installment': 4,
                'start_month_input': '2026-01',
                'notes': 'Valor devolvido no salário',
                'paid_this_month': 'on',
            },
        )
        self.assertEqual(response.status_code, 302)
        created = MonthlyPlanItem.objects.get(
            household=self.household, name='Metade do notebook'
        )
        self.assertEqual(created.end_month, date(2026, 5, 1))
        entry = MonthlyEntry.objects.get(item=created, month=date(2026, 1, 1))
        self.assertTrue(entry.is_paid)

    def test_toggle_paid_updates_entry_and_returns_recalculated_totals(self):
        url = reverse(
            'planner:entry_toggle_paid',
            kwargs={'item_id': self.item.pk, 'month_key': '2026-01'},
        )
        response = self.client.post(url, HTTP_ACCEPT='application/json')
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['is_paid'])
        self.assertEqual(payload['paid_total'], '650.00')
        self.assertEqual(payload['remaining_total'], '0.00')

        # Second toggle marks unpaid again
        response2 = self.client.post(url, HTTP_ACCEPT='application/json')
        self.assertFalse(response2.json()['is_paid'])

    def test_update_month_entry_amount_sets_exact_decimal(self):
        url = reverse(
            'planner:entry_update_amount',
            kwargs={'item_id': self.item.pk, 'month_key': '2026-02'},
        )
        response = self.client.post(
            url,
            {'amount': '712,45'},
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(response.status_code, 200)
        entry = MonthlyEntry.objects.get(item=self.item, month=date(2026, 2, 1))
        self.assertEqual(entry.amount, Decimal('712.45'))

    def test_household_isolation_blocks_other_household_mutations(self):
        self.client.force_login(self.other_user)
        toggle_url = reverse(
            'planner:entry_toggle_paid',
            kwargs={'item_id': self.item.pk, 'month_key': '2026-01'},
        )
        amount_url = reverse(
            'planner:entry_update_amount',
            kwargs={'item_id': self.item.pk, 'month_key': '2026-01'},
        )
        archive_url = reverse(
            'planner:item_archive',
            kwargs={'item_id': self.item.pk},
        )
        self.assertEqual(self.client.post(toggle_url).status_code, 404)
        self.assertEqual(
            self.client.post(amount_url, {'amount': '10.00'}).status_code, 404
        )
        self.assertEqual(self.client.post(archive_url).status_code, 404)

    def test_edit_and_archive_item_inside_household(self):
        edit_url = reverse('planner:item_edit', kwargs={'item_id': self.item.pk})
        self.assertEqual(self.client.get(edit_url).status_code, 200)

        resp = self.client.post(
            edit_url,
            {
                'direction': MonthlyPlanItem.EXPENSE,
                'name': 'Acordo de luz revisado',
                'debt_type': MonthlyPlanItem.INSTALLMENT,
                'financial_owner': self.owner_shared.pk,
                'due_day': 6,
                'default_amount': '680,50',
                'total_installments': 11,
                'starting_installment': 1,
                'start_month_input': '2026-01',
                'end_month_input': '2026-11',
                'notes': 'Atualizado',
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.item.refresh_from_db()
        self.assertEqual(self.item.name, 'Acordo de luz revisado')
        self.assertEqual(self.item.default_amount, Decimal('680.50'))

        arch_resp = self.client.post(
            reverse('planner:item_archive', kwargs={'item_id': self.item.pk}),
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(arch_resp.status_code, 200)
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_active)

    def test_invalid_amount_returns_400_json(self):
        url = reverse(
            'planner:entry_update_amount',
            kwargs={'item_id': self.item.pk, 'month_key': '2026-01'},
        )
        resp = self.client.post(
            url, {'amount': '-50,00'}, HTTP_ACCEPT='application/json'
        )
        self.assertEqual(resp.status_code, 400)
        resp2 = self.client.post(
            url, {'amount': 'abc'}, HTTP_ACCEPT='application/json'
        )
        self.assertEqual(resp2.status_code, 400)



class PlannerIntegrationTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='integracao@example.com',
            password='strong-password-123',
        )
        self.household = ensure_household_for_user(self.user)

    def test_sync_cards_requires_login_and_redirects_after_post(self):
        url = reverse('planner:sync_cards')
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertIn('/login/', self.client.post(url).url)

        self.client.force_login(self.user)
        summary = {
            'household_id': self.household.pk,
            'profile': 'all',
            'items_processed': 1,
            'cards_synced': 2,
            'entries_updated': 3,
            'items': [],
            'errors': [],
        }
        with mock.patch('planner.views.sync_household_cards', return_value=summary) as sync:
            response = self.client.post(url, {'profile': 'spouse'})
        self.assertRedirects(response, reverse('planner:connections'))
        self.assertEqual(sync.call_args.kwargs['profile'], 'spouse')

        with mock.patch('planner.views.sync_household_cards', return_value=summary):
            json_response = self.client.post(
                url, {'profile': 'bogus'}, HTTP_ACCEPT='application/json'
            )
        self.assertEqual(json_response.status_code, 200)
        self.assertEqual(json_response.json()['cards_synced'], 2)

    def test_chat_endpoint_answers_in_local_fallback_without_gemini_key(self):
        self.client.force_login(self.user)
        with mock.patch.dict('os.environ', {'GEMINI_API_KEY': ''}):
            response = self.client.post(
                '/ai/chat/',
                data={'message': 'Quanto falta pagar este mês?', 'history': []},
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        for key in ('answer', 'mode', 'model', 'sources', 'actions', 'tools_used'):
            self.assertIn(key, body)
        self.assertEqual(body['mode'], 'local_fallback')

    def test_month_page_renders_global_assistant_drawer(self):
        self.client.force_login(self.user)
        html = self.client.get('/plano/').content.decode('utf-8')
        self.assertIn('id="lar-assistant-drawer"', html)
        self.assertIn('data-chat-url="/ai/chat/"', html)
        self.assertNotRegex(html, r'(?i)\b(?:purple|violet)\b')

    def test_planner_api_is_mounted_and_requires_token(self):
        self.assertEqual(self.client.get('/api/planner/summary/').status_code, 401)
        with mock.patch.dict('os.environ', {'LAR_FINANCE_API_TOKEN': 'synthetic-api-token-1'}):
            response = self.client.get(
                '/api/planner/summary/',
                HTTP_AUTHORIZATION='Bearer synthetic-api-token-1',
            )
        self.assertEqual(response.status_code, 200)

    def test_webhook_routes_are_mounted(self):
        telegram = self.client.post(
            '/ai/webhooks/telegram/', data='{}', content_type='application/json'
        )
        self.assertIn(telegram.status_code, {403, 503})
        whatsapp = self.client.get('/ai/webhooks/whatsapp/')
        self.assertNotEqual(whatsapp.status_code, 404)

    def test_connect_pluggy_items_requires_login_and_validates_payload(self):
        url = reverse('planner:connect_pluggy_items')
        unauth = self.client.post(url, {'profile': 'self', 'item_ids': 'item-12345678'})
        self.assertEqual(unauth.status_code, 302)
        self.assertIn('/login/', unauth.url)

        self.client.force_login(self.user)
        empty_resp = self.client.post(
            url,
            {'profile': 'self', 'item_ids': '   '},
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(empty_resp.status_code, 400)

        bad_profile = self.client.post(
            url,
            {'profile': 'other', 'item_ids': 'item-12345678'},
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(bad_profile.status_code, 400)

    def test_connect_pluggy_items_links_multiple_ids_for_self_and_spouse(self):
        url = reverse('planner:connect_pluggy_items')
        self.client.force_login(self.user)

        def fake_sync(*, household, user, client, item_id, owner_profile):
            return {
                'item_id': item_id,
                'owner_profile': owner_profile,
                'cards_synced': 1,
                'entries_updated': 3,
            }

        with (
            mock.patch(
                'planner.views.PluggyCredentials.from_environment',
                return_value=mock.MagicMock(),
            ) as cred_mock,
            mock.patch(
                'planner.views.sync_item_cards_to_planner',
                side_effect=fake_sync,
            ) as sync_mock,
        ):
            resp = self.client.post(
                url,
                {
                    'profile': 'spouse',
                    'item_ids': 'item-aaaa1111, item-bbbb2222\nitem-aaaa1111',
                },
                HTTP_ACCEPT='application/json',
            )

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['profile'], 'spouse')
        self.assertEqual(data['items_processed'], 2)
        self.assertEqual(data['cards_synced'], 2)
        self.assertEqual(data['entries_updated'], 6)
        cred_mock.assert_called_once_with(profile='spouse')
        called_ids = [c.kwargs['item_id'] for c in sync_mock.call_args_list]
        self.assertEqual(called_ids, ['item-aaaa1111', 'item-bbbb2222'])
        self.assertTrue(
            all(c.kwargs['owner_profile'] == 'spouse' for c in sync_mock.call_args_list)
        )

    def test_paid_cards_show_zero_open_while_preserving_historical_totals(self):
        owner_self = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        card = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=owner_self,
            name='Cartão Nubank',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=10,
            default_amount=Decimal('0.00'),
            start_month=date(2026, 1, 1),
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=card,
            month=date(2026, 1, 1),
            amount=Decimal('1908.00'),
            is_paid=True,
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=card,
            month=date(2026, 2, 1),
            amount=Decimal('297.00'),
            is_paid=False,
        )

        snap = build_month_snapshot(household=self.household, month=date(2026, 1, 1))
        self.assertEqual(snap['cards_total'], Decimal('1908.00'))
        self.assertEqual(snap['cards_open_total'], Decimal('0.00'))
        self.assertEqual(snap['cards_paid_total'], Decimal('1908.00'))
        self.assertEqual(snap['open_cards'], [])
        self.assertEqual(snap['card_future_series'][0]['total'], Decimal('0.00'))
        self.assertEqual(snap['card_future_series'][1]['total'], Decimal('297.00'))

        cards_ctx = build_cards_and_debts(household=self.household, month=date(2026, 1, 1))
        self.assertEqual(cards_ctx['cards_current_total'], Decimal('1908.00'))
        self.assertEqual(cards_ctx['cards_current_open_total'], Decimal('0.00'))
        self.assertEqual(cards_ctx['cards_current_paid_total'], Decimal('1908.00'))
        self.assertEqual(cards_ctx['cards_future_total'], Decimal('297.00'))

        self.client.force_login(self.user)
        month_resp = self.client.get(reverse('planner:month'), {'mes': '2026-01'})
        month_html = month_resp.content.decode('utf-8')
        self.assertIn('Tudo pago', month_html)
        self.assertIn('Todas as faturas de janeiro de 2026 estão pagas (R$ 1.908,00 quitados).', month_html)

        cards_resp = self.client.get(reverse('planner:cards'), {'mes': '2026-01'})
        cards_html = cards_resp.content.decode('utf-8')
        self.assertIn('Cartões em aberto', cards_html)
        self.assertIn('R$</span>0,00', cards_html)
        self.assertIn('Quitada: R$ 1.908,00', cards_html)

    def test_income_arrival_day_is_editable_and_shown_in_month_and_projection(self):
        owner_self = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        sal = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=owner_self,
            name='Salário principal',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.INCOME_FIXED,
            due_day=None,
            default_amount=Decimal('8000.00'),
            start_month=date(2026, 1, 1),
        )
        freela = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=owner_self,
            name='Projeto extra',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.INCOME_EXTRA,
            due_day=2,
            default_amount=Decimal('1000.00'),
            start_month=date(2026, 1, 1),
        )
        expense = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=owner_self,
            name='Internet',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.FIXED,
            due_day=10,
            default_amount=Decimal('109.00'),
            start_month=date(2026, 1, 1),
        )

        self.client.force_login(self.user)

        inc_edit_html = self.client.get(
            reverse('planner:item_edit', kwargs={'item_id': sal.pk})
        ).content.decode('utf-8')
        self.assertIn('Dia que entra (1 a 31)', inc_edit_html)

        exp_edit_html = self.client.get(
            reverse('planner:item_edit', kwargs={'item_id': expense.pk})
        ).content.decode('utf-8')
        self.assertIn('Dia do vencimento (1 a 31)', exp_edit_html)

        post_resp = self.client.post(
            reverse('planner:item_edit', kwargs={'item_id': sal.pk}),
            {
                'direction': MonthlyPlanItem.INCOME,
                'debt_type': MonthlyPlanItem.INCOME_FIXED,
                'name': 'Salário principal',
                'financial_owner': owner_self.pk,
                'due_day': 5,
                'default_amount': '8500,00',
                'start_month_input': '2026-01',
                'end_month_input': '',
                'notes': '',
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        sal.refresh_from_db()
        self.assertEqual(sal.due_day, 5)
        self.assertEqual(sal.default_amount, Decimal('8500.00'))

        month_html = self.client.get(
            reverse('planner:month'), {'mes': '2026-01'}
        ).content.decode('utf-8')
        self.assertIn('Dia que entra', month_html)
        self.assertIn('Dia 02', month_html)
        self.assertIn('Dia 05', month_html)
        incomes_section = month_html[month_html.index('Entradas de'):]
        self.assertLess(incomes_section.index(freela.name), incomes_section.index(sal.name))

        proj_html = self.client.get(
            reverse('planner:projection'), {'mes': '2026-01'}
        ).content.decode('utf-8')
        self.assertIn('Grade mensal de entradas', proj_html)
        self.assertIn(
            reverse('planner:item_edit', kwargs={'item_id': sal.pk}),
            proj_html,
        )

    def test_card_statement_endpoint_and_clickable_paid_toggle_on_cards_screen(self):
        owner_self = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        card = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=owner_self,
            name='Cartão Nubank',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=11,
            default_amount=Decimal('0.00'),
            start_month=date(2026, 1, 1),
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=card,
            month=date(2026, 1, 1),
            amount=Decimal('350.00'),
            is_paid=False,
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=card,
            external_id='tx-stmt-1',
            bill_month=date(2026, 1, 1),
            transaction_date=date(2025, 12, 20),
            description='SUPERMERCADO CENTRAL',
            category='Groceries',
            amount=Decimal('250.00'),
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=card,
            external_id='tx-stmt-2',
            bill_month=date(2026, 1, 1),
            transaction_date=date(2025, 12, 22),
            description='FARMACIA VIDA',
            category='Pharmacy',
            amount=Decimal('100.00'),
            installment_number=2,
            total_installments=4,
        )

        other_user = User.objects.create_user(
            email='vizinho-stmt@example.com',
            password='strong-password-123',
        )
        other_household = ensure_household_for_user(other_user)
        other_owner = FinancialOwner.objects.get(
            household=other_household, type=FinancialOwner.SELF
        )
        other_card = MonthlyPlanItem.objects.create(
            household=other_household,
            created_by=other_user,
            financial_owner=other_owner,
            name='Cartão Outro Lar',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            start_month=date(2026, 1, 1),
        )

        self.client.force_login(self.user)

        cards_html = self.client.get(
            reverse('planner:cards'), {'mes': '2026-01'}
        ).content.decode('utf-8')
        stmt_url = reverse(
            'planner:card_statement',
            kwargs={'item_id': card.pk, 'month_key': '2026-01'},
        )
        toggle_url = reverse(
            'planner:entry_toggle_paid',
            kwargs={'item_id': card.pk, 'month_key': '2026-01'},
        )
        self.assertIn(stmt_url, cards_html)
        self.assertIn(toggle_url, cards_html)
        self.assertNotRegex(cards_html, r'(?i)\b(?:purple|violet)\b')

        stmt_resp = self.client.get(stmt_url)
        self.assertEqual(stmt_resp.status_code, 200)
        payload = stmt_resp.json()
        self.assertEqual(payload['card_name'], 'Cartão Nubank')
        self.assertEqual(payload['charges_count'], 2)
        self.assertEqual(payload['charges_total_fmt'], '350,00')
        self.assertEqual(payload['charges'][0]['description'], 'FARMACIA VIDA')
        self.assertEqual(payload['charges'][0]['installment'], '2/4')

        # Household isolation enforced on card statement endpoint
        other_resp = self.client.get(
            reverse(
                'planner:card_statement',
                kwargs={'item_id': other_card.pk, 'month_key': '2026-01'},
            )
        )
        self.assertEqual(other_resp.status_code, 404)

        # Toggle paid also returns updated cards_open_total_fmt
        toggle_resp = self.client.post(toggle_url, HTTP_ACCEPT='application/json')
        self.assertEqual(toggle_resp.status_code, 200)
        self.assertEqual(toggle_resp.json()['cards_open_total_fmt'], '0,00')


class CardRecurringAndExpensesDetailTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='recorrentes@example.com',
            password='strong-password-123',
        )
        self.household = ensure_household_for_user(self.user)
        self.owner_self = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        account = Account.objects.create(
            user=self.user,
            household=self.household,
            financial_owner=self.owner_self,
            name='Inter Gold',
            type=Account.CREDIT,
        )
        pluggy_item = PluggyItem.objects.create(
            household=self.household,
            item_id='item-rec-1',
            connector_id=200,
            connector_name='MeuPluggy',
            status='UPDATED',
        )
        link = PluggyAccountLink.objects.create(
            household=self.household,
            item=pluggy_item,
            pluggy_account_id='acc-rec-1',
            account=account,
            pluggy_type='CREDIT',
            pluggy_subtype='CREDIT_CARD',
            is_tracked=False,
        )
        self.card = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_self,
            name='Cartão Inter (GOLD)',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=12,
            default_amount=Decimal('0.00'),
            start_month=date(2026, 9, 1),
            pluggy_account_link=link,
        )

    def test_auto_detection_reconciliation_and_no_double_count(self):
        # Historical charges: 3 consecutive months of Anthropic Claude (110.00)
        # plus IOF (should be ignored) and old gym charge stopped 4 months ago.
        for m, tx_d in (
            (date(2026, 10, 1), date(2026, 9, 20)),
            (date(2026, 11, 1), date(2026, 10, 20)),
            (date(2026, 12, 1), date(2026, 11, 20)),
        ):
            CardStatementCharge.objects.create(
                household=self.household,
                item=self.card,
                external_id=f'claude-{m:%Y-%m}',
                bill_month=m,
                transaction_date=tx_d,
                description='anthropic claude sub san francisco',
                category='Subscriptions',
                amount=Decimal('110.00'),
            )
            CardStatementCharge.objects.create(
                household=self.household,
                item=self.card,
                external_id=f'iof-{m:%Y-%m}',
                bill_month=m,
                transaction_date=tx_d,
                description='IOF de compra internacional',
                amount=Decimal('5.12'),
            )

        MonthlyEntry.objects.create(
            household=self.household,
            item=self.card,
            month=date(2026, 12, 1),
            amount=Decimal('500.00'),
            is_paid=True,
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='jan-spot-1',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 14),
            description='MERCADO CENTRAL',
            category='Groceries',
            amount=Decimal('44.25'),
        )

        rules = detect_recurring_rules_for_card(
            household=self.household,
            plan_item=self.card,
            reference_month=date(2026, 12, 15),
        )
        self.assertEqual(len(rules), 1)
        rule = rules[0]
        self.assertEqual(rule.match_pattern, 'anthropic claude sub san francisco')
        self.assertEqual(rule.expected_amount, Decimal('110.00'))

        # Before real Jan charge arrives -> Forecast stays separate from MonthlyEntry,
        # while build_month_snapshot sums it into expenses_total (44.25 + 110.00 = 154.25).
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=3,
            sync_entry_totals=True,
        )
        jan_entry = MonthlyEntry.objects.get(item=self.card, month=date(2027, 1, 1))
        self.assertEqual(jan_entry.amount, Decimal('44.25'))
        snap_before = build_month_snapshot(household=self.household, month=date(2027, 1, 1))
        self.assertEqual(snap_before['expenses_total'], Decimal('154.25'))
        self.assertTrue(
            CardStatementCharge.objects.filter(
                item=self.card,
                bill_month=date(2027, 1, 1),
                recurring_rule=rule,
            ).exists()
        )
        # Paid Dez/26 remains untouched
        self.assertFalse(
            CardStatementCharge.objects.filter(
                item=self.card,
                bill_month=date(2026, 12, 1),
                recurring_rule=rule,
            ).exists()
        )

        # Now real Claude charge arrives on Jan statement -> Forecast leaves automatically!
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='claude-real-2027-01',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 20),
            description='ANTHROPIC CLAUDE SUB SAN FRANCISCO CA',
            category='Subscriptions',
            amount=Decimal('112.50'),
        )
        rec = reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=3,
            sync_entry_totals=True,
        )
        self.assertEqual(rec['reconciled'], 1)
        self.assertFalse(
            CardStatementCharge.objects.filter(
                item=self.card,
                bill_month=date(2027, 1, 1),
                recurring_rule=rule,
            ).exists()
        )
        jan_entry.refresh_from_db()
        self.assertEqual(jan_entry.amount, Decimal('156.75'))
        snap_after = build_month_snapshot(household=self.household, month=date(2027, 1, 1))
        self.assertEqual(snap_after['expenses_total'], Decimal('156.75'))
        # Future Feb/27 remains projected!
        self.assertTrue(
            CardStatementCharge.objects.filter(
                item=self.card,
                bill_month=date(2027, 2, 1),
                recurring_rule=rule,
            ).exists()
        )

    def test_detailed_card_expenses_page_manual_recurring_and_toggle(self):
        self.client.force_login(self.user)
        create_resp = self.client.post(
            reverse('planner:card_recurring_create'),
            {
                'mes': '2027-01',
                'item_id': self.card.pk,
                'name': 'ChatGPT Plus',
                'expected_amount': '105,00',
                'expected_day': 22,
                'match_pattern': 'openai chatgpt',
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        rule = CardRecurringRule.objects.get(
            household=self.household, item=self.card, match_pattern='openai chatgpt'
        )
        self.assertTrue(rule.is_active)

        html = self.client.get(
            reverse('planner:card_expenses'), {'mes': '2027-01'}
        ).content.decode('utf-8')
        self.assertIn('Faturas e gastos', html)
        self.assertIn('ChatGPT Plus', html)
        self.assertIn('Prevista', html)
        self.assertIn('105,00', html)
        self.assertNotRegex(html, r'(?i)\b(?:purple|violet)\b')

        # Pausing removes forecast from Jan/27
        toggle_resp = self.client.post(
            reverse('planner:card_recurring_toggle', kwargs={'rule_id': rule.pk}),
            {'mes': '2027-01', 'cartao': self.card.pk},
        )
        self.assertEqual(toggle_resp.status_code, 302)
        rule.refresh_from_db()
        self.assertFalse(rule.is_active)
        self.assertTrue(rule.is_dismissed)
        self.assertFalse(
            CardStatementCharge.objects.filter(
                item=self.card,
                bill_month=date(2027, 1, 1),
                recurring_rule=rule,
            ).exists()
        )

        # Auto-detection respects dismissal flag
        for m, tx_d in (
            (date(2026, 11, 1), date(2026, 10, 22)),
            (date(2026, 12, 1), date(2026, 11, 22)),
        ):
            CardStatementCharge.objects.create(
                household=self.household,
                item=self.card,
                external_id=f'gpt-hist-{m:%Y-%m}',
                bill_month=m,
                transaction_date=tx_d,
                description='OPENAI CHATGPT',
                amount=Decimal('105.00'),
            )
        detect_recurring_rules_for_card(
            household=self.household,
            plan_item=self.card,
            reference_month=date(2026, 12, 15),
        )
        rule.refresh_from_db()
        self.assertTrue(rule.is_dismissed)
        self.assertFalse(rule.is_active)

    def test_trailing_tier_detection_and_manual_usd_recurring_rule(self):
        # Apple one-off purchase (49.90 in Sep) plus two consecutive 5.90 charges (Dec & Jan)
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='apple-sep',
            bill_month=date(2026, 9, 1),
            transaction_date=date(2026, 8, 27),
            description='Apple.Com/Bill',
            amount=Decimal('49.90'),
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='apple-dec',
            bill_month=date(2026, 12, 1),
            transaction_date=date(2026, 11, 4),
            description='Apple.Com/Bill',
            amount=Decimal('5.90'),
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='apple-jan',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 4),
            description='Apple.Com/Bill',
            amount=Decimal('5.90'),
        )

        rules = detect_recurring_rules_for_card(
            household=self.household,
            plan_item=self.card,
            reference_month=date(2026, 12, 15),
        )
        apple_rule = next(r for r in rules if r.match_pattern == 'apple com bill')
        self.assertEqual(apple_rule.expected_amount, Decimal('5.90'))

        # Manual USD recurring rule converts using R$ 6.00/USD
        self.client.force_login(self.user)
        resp = self.client.post(
            reverse('planner:card_recurring_create'),
            {
                'mes': '2027-01',
                'item_id': self.card.pk,
                'name': 'ChatGPT Plus',
                'currency_code': 'USD',
                'expected_amount': '20,00',
                'expected_day': 22,
                'match_pattern': 'openai chatgpt',
            },
        )
        self.assertEqual(resp.status_code, 302)
        gpt_rule = CardRecurringRule.objects.get(
            household=self.household, item=self.card, match_pattern='openai chatgpt'
        )
        self.assertEqual(gpt_rule.currency_code, 'USD')
        self.assertEqual(gpt_rule.foreign_amount, Decimal('20.00'))
        self.assertEqual(gpt_rule.expected_amount, Decimal('120.00'))

        html = self.client.get(
            reverse('planner:card_expenses'), {'mes': '2027-01'}
        ).content.decode('utf-8')
        self.assertIn('120,00', html)
        self.assertIn('US$ 20,00', html)

    def test_month_home_displays_pending_card_forecasts_and_decrements_when_debited(self):
        CardRecurringRule.objects.create(
            household=self.household,
            item=self.card,
            name='Anthropic Claude',
            match_pattern='anthropic claude',
            currency_code='BRL',
            expected_amount=Decimal('110.00'),
            expected_day=18,
            is_active=True,
        )
        CardRecurringRule.objects.create(
            household=self.household,
            item=self.card,
            name='Contabo',
            match_pattern='contabo',
            currency_code='USD',
            foreign_amount=Decimal('5.40'),
            expected_amount=Decimal('32.40'),
            expected_day=29,
            is_active=True,
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='jan-spot-home-1',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 14),
            description='MERCADO CENTRAL',
            category='Groceries',
            amount=Decimal('200.00'),
        )

        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=2,
            sync_entry_totals=True,
        )

        snap = build_month_snapshot(household=self.household, month=date(2027, 1, 1))
        # Option A: card row holds pure bank bill (200.00); totals include separate forecast (142.40)
        self.assertEqual(snap['cards_open_total'], Decimal('200.00'))
        self.assertEqual(snap['cards_posted_open_total'], Decimal('200.00'))
        self.assertEqual(snap['cards_open_with_forecast_total'], Decimal('342.40'))
        self.assertEqual(snap['expenses_total'], Decimal('342.40'))
        self.assertEqual(snap['card_recurring_forecast_total'], Decimal('142.40'))
        self.assertEqual(snap['card_recurring_forecast_count'], 2)
        self.assertEqual(snap['card_recurring_reconciled_count'], 0)
        card_row = next(r for r in snap['expense_rows'] if r.item.id == self.card.pk)
        self.assertEqual(card_row.amount, Decimal('200.00'))
        self.assertEqual(card_row.recurring_forecast_amount, Decimal('142.40'))
        self.assertEqual(card_row.recurring_forecast_count, 2)
        self.assertEqual(card_row.posted_card_amount, Decimal('200.00'))

        proj = build_projection_matrix(
            household=self.household, start_month=date(2027, 1, 1), months_count=2
        )
        self.assertTrue(proj['has_card_recurring_forecasts'])
        self.assertEqual(proj['card_recurring_forecast_row'], [Decimal('142.40'), Decimal('142.40')])
        self.assertEqual(proj['totals_expenses'][0], Decimal('342.40'))

        # Owner filter isolates forecasts to the selected titular
        spouse_snap = build_month_snapshot(
            household=self.household,
            month=date(2027, 1, 1),
            owner_param='spouse',
        )
        self.assertEqual(spouse_snap['card_recurring_forecast_total'], Decimal('0.00'))
        self.assertEqual(spouse_snap['card_recurring_forecasts'], [])

        self.client.force_login(self.user)
        home_url = reverse('planner:month')
        html = self.client.get(home_url, {'mes': '2027-01'}).content.decode('utf-8')
        self.assertIn('Gastos previstos nos cartões (ainda não debitaram)', html)
        self.assertIn('Anthropic Claude', html)
        self.assertIn('Contabo', html)
        self.assertIn('142,40', html)
        self.assertIn('200,00', html)
        self.assertIn('USD 5,40', html)
        self.assertIn('Ainda não debitou', html)
        self.assertNotRegex(html, r'(?i)\b(?:purple|violet)\b')

        proj_html = self.client.get(
            reverse('planner:projection'), {'mes': '2027-01'}
        ).content.decode('utf-8')
        self.assertIn('Previsto nos cartões (assinaturas)', proj_html)
        self.assertIn('142,40', proj_html)

        # 1st subscription debits -> leaves pending forecasts and enters posted bill
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='jan-claude-debited',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 18),
            description='ANTHROPIC CLAUDE SUB',
            category='Subscriptions',
            amount=Decimal('112.00'),
        )
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=2,
            sync_entry_totals=True,
        )

        snap_after_one = build_month_snapshot(
            household=self.household, month=date(2027, 1, 1)
        )
        self.assertEqual(snap_after_one['card_recurring_forecast_total'], Decimal('32.40'))
        self.assertEqual(snap_after_one['card_recurring_forecast_count'], 1)
        self.assertEqual(snap_after_one['card_recurring_reconciled_count'], 1)
        self.assertEqual(snap_after_one['cards_posted_open_total'], Decimal('312.00'))
        self.assertEqual(snap_after_one['cards_open_total'], Decimal('312.00'))
        self.assertEqual(snap_after_one['expenses_total'], Decimal('344.40'))

        html_after_one = self.client.get(home_url, {'mes': '2027-01'}).content.decode('utf-8')
        self.assertIn('32,40', html_after_one)
        self.assertIn('Contabo', html_after_one)
        self.assertIn('1 já debitada', html_after_one)
        self.assertNotIn('Anthropic Claude', html_after_one)

        # 2nd subscription debits -> pending forecasts drop to R$ 0,00
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='jan-contabo-debited',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 29),
            description='CONTABO PAYMENT',
            category='Subscriptions',
            amount=Decimal('31.43'),
        )
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=2,
            sync_entry_totals=True,
        )

        snap_all_debited = build_month_snapshot(
            household=self.household, month=date(2027, 1, 1)
        )
        self.assertEqual(snap_all_debited['card_recurring_forecast_total'], Decimal('0.00'))
        self.assertEqual(snap_all_debited['card_recurring_forecast_count'], 0)
        self.assertEqual(snap_all_debited['card_recurring_reconciled_count'], 2)
        self.assertEqual(snap_all_debited['cards_posted_open_total'], Decimal('343.43'))
        self.assertEqual(snap_all_debited['cards_open_total'], Decimal('343.43'))
        self.assertEqual(snap_all_debited['expenses_total'], Decimal('343.43'))

        html_all_debited = self.client.get(home_url, {'mes': '2027-01'}).content.decode('utf-8')
        self.assertIn('Previsto pendente: R$ 0,00', html_all_debited)
        self.assertIn('2 já debitadas', html_all_debited)

        # Paying the bill clears open cards and hides the pending forecast section
        MonthlyEntry.objects.filter(
            household=self.household, item=self.card, month=date(2027, 1, 1)
        ).update(is_paid=True)
        paid_snap = build_month_snapshot(household=self.household, month=date(2027, 1, 1))
        self.assertEqual(paid_snap['card_recurring_forecast_total'], Decimal('0.00'))
        self.assertEqual(paid_snap['open_cards'], [])
        html_paid = self.client.get(home_url, {'mes': '2027-01'}).content.decode('utf-8')
        self.assertNotIn('Gastos previstos nos cartões (ainda não debitaram)', html_paid)

    def test_card_limits_unified_split_and_forecast_deduction_without_double_count(self):
        owner_spouse = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SPOUSE
        )
        self.card.credit_limit = Decimal('5000.00')
        self.card.available_credit_limit = Decimal('2535.26')
        self.card.closing_day = 4
        self.card.save(update_fields=['credit_limit', 'available_credit_limit', 'closing_day'])

        CardRecurringRule.objects.create(
            household=self.household,
            item=self.card,
            name='Anthropic Claude',
            match_pattern='anthropic claude',
            currency_code='BRL',
            expected_amount=Decimal('110.00'),
            expected_day=18,
            is_active=True,
        )
        CardRecurringRule.objects.create(
            household=self.household,
            item=self.card,
            name='Contabo',
            match_pattern='contabo',
            currency_code='USD',
            foreign_amount=Decimal('5.40'),
            expected_amount=Decimal('32.40'),
            expected_day=29,
            is_active=True,
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=self.card,
            month=date(2026, 12, 1),
            amount=Decimal('900.00'),
            is_paid=True,
        )
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=2,
            sync_entry_totals=True,
        )

        # Manual card for spouse (no live available_credit_limit from Pluggy)
        spouse_card = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=owner_spouse,
            name='Cartão Ericka Nubank',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=15,
            default_amount=Decimal('0.00'),
            credit_limit=Decimal('4000.00'),
            start_month=date(2026, 12, 1),
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=spouse_card,
            month=date(2027, 1, 1),
            amount=Decimal('1500.00'),
            is_paid=False,
        )

        data = build_cards_and_debts(household=self.household, month=date(2027, 1, 1))
        summary = data['limits_summary']
        self.assertEqual(summary['total']['credit_limit'], Decimal('9000.00'))
        self.assertEqual(summary['total']['used_amount'], Decimal('3964.74'))
        self.assertEqual(summary['total']['pending_forecast'], Decimal('142.40'))
        self.assertEqual(summary['total']['free_after_forecast'], Decimal('4892.86'))

        by_owner = {g['owner_param']: g for g in summary['by_owner']}
        self.assertEqual(by_owner['self']['free_after_forecast'], Decimal('2392.86'))
        self.assertEqual(by_owner['spouse']['free_after_forecast'], Decimal('2500.00'))

        # Paid Dec/26 still looks at open Jan/27 cycle for self.card's pending forecast
        dec_data = build_cards_and_debts(household=self.household, month=date(2026, 12, 1))
        dec_by_owner = {g['owner_param']: g for g in dec_data['limits_summary']['by_owner']}
        self.assertEqual(dec_by_owner['self']['pending_forecast'], Decimal('142.40'))
        self.assertEqual(dec_by_owner['self']['free_after_forecast'], Decimal('2392.86'))

        # Claude debits: bank lowers available limit by 110.00 and forecast drops out -> zero double-count
        self.card.available_credit_limit = Decimal('2425.26')
        self.card.save(update_fields=['available_credit_limit'])
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='claude-debited-limit-test',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 18),
            description='ANTHROPIC CLAUDE SUB',
            category='Subscriptions',
            amount=Decimal('110.00'),
        )
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=2,
            sync_entry_totals=True,
        )

        after_data = build_cards_and_debts(household=self.household, month=date(2027, 1, 1))
        after_self = next(
            g for g in after_data['limits_summary']['by_owner'] if g['owner_param'] == 'self'
        )
        self.assertEqual(after_self['pending_forecast'], Decimal('32.40'))
        self.assertEqual(after_self['used_amount'], Decimal('2574.74'))
        self.assertEqual(after_self['free_after_forecast'], Decimal('2392.86'))

        # Verify both pages render limits and stay free of purple/violet
        self.client.force_login(self.user)
        cards_html = self.client.get(
            reverse('planner:cards'), {'mes': '2027-01'}
        ).content.decode('utf-8')
        self.assertIn('Limites de crédito', cards_html)
        self.assertIn('Geral (Casal)', cards_html)
        self.assertIn('2.392,86', cards_html)
        self.assertIn('2.500,00', cards_html)
        self.assertIn('4.892,86', cards_html)
        self.assertIn('Fecha dia 04', cards_html)
        self.assertIn('Melhor dia 05', cards_html)
        self.assertNotRegex(cards_html, r'(?i)\b(?:purple|violet)\b')

        home_html = self.client.get(
            reverse('planner:month'), {'mes': '2027-01'}
        ).content.decode('utf-8')
        self.assertIn('Limite livre após previstos', home_html)
        self.assertIn('4.892,86', home_html)
        self.assertNotRegex(home_html, r'(?i)\b(?:purple|violet)\b')

    def test_planned_installment_card_purchases_with_closing_day_and_projection(self):
        # Pure helper matrix covering normal & wrap-around closing/due pairs
        self.assertEqual(
            first_bill_month_for_purchase(
                purchase_date=date(2027, 1, 5), closing_day=4, due_day=11
            ),
            date(2027, 2, 1),
        )
        self.assertEqual(
            first_bill_month_for_purchase(
                purchase_date=date(2027, 2, 5), closing_day=4, due_day=11
            ),
            date(2027, 3, 1),
        )
        self.assertEqual(
            first_bill_month_for_purchase(
                purchase_date=date(2027, 1, 3), closing_day=4, due_day=11
            ),
            date(2027, 1, 1),
        )
        self.assertEqual(
            first_bill_month_for_purchase(
                purchase_date=date(2027, 1, 10), closing_day=25, due_day=5
            ),
            date(2027, 2, 1),
        )
        self.assertEqual(
            first_bill_month_for_purchase(
                purchase_date=date(2027, 1, 26), closing_day=25, due_day=5
            ),
            date(2027, 3, 1),
        )

        self.card.closing_day = 4
        self.card.due_day = 11
        self.card.save(update_fields=['closing_day', 'due_day'])
        self.client.force_login(self.user)

        # Scenario 1: purchase on Jan 5 in 10x of R$ 223,16 -> first bill Feb/27
        resp1 = self.client.post(
            reverse('planner:card_recurring_create'),
            {
                'mes': '2027-01',
                'item_id': self.card.pk,
                'name': 'Compra Jan 2k',
                'currency_code': 'BRL',
                'expected_amount': '223,16',
                'amount_mode': 'installment',
                'total_installments': '10',
                'purchase_date': '2027-01-05',
            },
            follow=True,
        )
        self.assertEqual(resp1.status_code, 200)
        rule1 = CardRecurringRule.objects.get(
            household=self.household, item=self.card, match_pattern='compra jan 2k'
        )
        self.assertEqual(rule1.start_month, date(2027, 2, 1))
        self.assertEqual(rule1.total_installments, 10)
        self.assertEqual(rule1.expected_amount, Decimal('223.16'))
        r1_charges = list(
            CardStatementCharge.objects.filter(recurring_rule=rule1).order_by('bill_month')
        )
        self.assertEqual(len(r1_charges), 10)
        self.assertEqual(r1_charges[0].bill_month, date(2027, 2, 1))
        self.assertEqual(r1_charges[0].installment_short, '1/10')
        self.assertEqual(r1_charges[-1].bill_month, date(2027, 11, 1))
        self.assertEqual(r1_charges[-1].installment_short, '10/10')

        # Scenario 2: purchase on Feb 5 of R$ 2.400,00 total in 10x -> R$ 240,00/month, first bill Mar/27
        resp2 = self.client.post(
            reverse('planner:card_recurring_create'),
            {
                'mes': '2027-01',
                'item_id': self.card.pk,
                'name': 'Compra Fev sem juros',
                'currency_code': 'BRL',
                'expected_amount': '2400,00',
                'amount_mode': 'total',
                'total_installments': '10',
                'purchase_date': '2027-02-05',
            },
            follow=True,
        )
        self.assertEqual(resp2.status_code, 200)
        rule2 = CardRecurringRule.objects.get(
            household=self.household,
            item=self.card,
            match_pattern='compra fev sem juros',
        )
        self.assertEqual(rule2.start_month, date(2027, 3, 1))
        self.assertEqual(rule2.total_installments, 10)
        self.assertEqual(rule2.expected_amount, Decimal('240.00'))
        r2_charges = list(
            CardStatementCharge.objects.filter(recurring_rule=rule2).order_by('bill_month')
        )
        self.assertEqual(len(r2_charges), 10)
        self.assertEqual(r2_charges[0].bill_month, date(2027, 3, 1))
        self.assertEqual(r2_charges[-1].bill_month, date(2027, 12, 1))

        # Projection matrix reflects exact installment cadence across Jan-Jun/27
        proj = build_projection_matrix(
            household=self.household, start_month=date(2027, 1, 1), months_count=6
        )
        self.assertEqual(
            proj['card_recurring_forecast_row'],
            [
                Decimal('0.00'),
                Decimal('223.16'),
                Decimal('463.16'),
                Decimal('463.16'),
                Decimal('463.16'),
                Decimal('463.16'),
            ],
        )

        # Home page renders installment chips and totals per month
        feb_html = self.client.get(reverse('planner:month'), {'mes': '2027-02'}).content.decode('utf-8')
        self.assertIn('Compra Jan 2k', feb_html)
        self.assertIn('1/10', feb_html)
        self.assertIn('223,16', feb_html)
        self.assertNotIn('Compra Fev sem juros', feb_html)

        mar_html = self.client.get(reverse('planner:month'), {'mes': '2027-03'}).content.decode('utf-8')
        self.assertIn('Compra Jan 2k', mar_html)
        self.assertIn('Compra Fev sem juros', mar_html)
        self.assertIn('2/10', mar_html)
        self.assertIn('1/10', mar_html)
        self.assertIn('463,16', mar_html)

        # Real posted debit in Feb/27 reconciles out 1/10 while 2/10..10/10 remain
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='real-jan-2k-feb',
            bill_month=date(2027, 2, 1),
            transaction_date=date(2027, 1, 5),
            description='COMPRA JAN 2K LOJA',
            amount=Decimal('223.16'),
            installment_number=1,
            total_installments=10,
        )
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=12,
            sync_entry_totals=True,
        )
        self.assertFalse(
            CardStatementCharge.objects.filter(
                recurring_rule=rule1, bill_month=date(2027, 2, 1)
            ).exists()
        )
        self.assertEqual(
            CardStatementCharge.objects.filter(recurring_rule=rule1).count(), 9
        )

        # Pausing Scenario 2 clears all 10 projected rows cleanly
        self.client.post(
            reverse('planner:card_recurring_toggle', kwargs={'rule_id': rule2.pk}),
            {'mes': '2027-03', 'cartao': self.card.pk},
        )
        self.assertEqual(
            CardStatementCharge.objects.filter(recurring_rule=rule2).count(), 0
        )

    def test_card_recurring_edit_updates_fields_installments_and_card_transfer(self):
        second_card = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_self,
            name='Cartão Nubank',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=11,
            closing_day=4,
            default_amount=Decimal('0.00'),
            start_month=date(2026, 9, 1),
        )
        other_user = User.objects.create_user(
            email='outro-lar@example.com',
            password='strong-password-123',
        )
        ensure_household_for_user(other_user)

        self.client.force_login(self.user)
        self.client.post(
            reverse('planner:card_recurring_create'),
            {
                'mes': '2027-01',
                'item_id': self.card.pk,
                'name': 'Notebook Antigo',
                'currency_code': 'BRL',
                'expected_amount': '300,00',
                'amount_mode': 'installment',
                'total_installments': '6',
                'start_month': '2027-02',
                'expected_day': '15',
            },
        )
        rule = CardRecurringRule.objects.get(
            household=self.household,
            item=self.card,
            match_pattern='notebook antigo',
        )
        self.assertEqual(
            CardStatementCharge.objects.filter(recurring_rule=rule).count(), 6
        )

        # Listing page exposes Editar, Pausar and Excluir actions
        list_html = self.client.get(
            reverse('planner:card_expenses'), {'mes': '2027-02'}
        ).content.decode('utf-8')
        edit_url = reverse('planner:card_recurring_edit', kwargs={'rule_id': rule.pk})
        self.assertIn(edit_url, list_html)
        self.assertIn('Editar', list_html)
        self.assertIn('Pausar', list_html)
        self.assertIn('Excluir', list_html)
        self.assertNotRegex(list_html, r'(?i)\b(?:purple|violet)\b')

        # GET edit page returns pre-filled form
        get_resp = self.client.get(edit_url, {'mes': '2027-02', 'cartao': self.card.pk})
        self.assertEqual(get_resp.status_code, 200)
        edit_html = get_resp.content.decode('utf-8')
        self.assertIn('Notebook Antigo', edit_html)
        self.assertIn('300,00', edit_html)
        self.assertIn('2027-02', edit_html)
        self.assertNotRegex(edit_html, r'(?i)\b(?:purple|violet)\b')

        # Create another rule on second_card to verify duplicate collision handling
        CardRecurringRule.objects.create(
            household=self.household,
            item=second_card,
            name='Assinatura Duplicada',
            match_pattern='assinatura duplicada',
            expected_amount=Decimal('50.00'),
            expected_day=10,
        )
        coll_resp = self.client.post(
            edit_url,
            {
                'mes': '2027-02',
                'item_id': second_card.pk,
                'name': 'Assinatura Duplicada',
                'currency_code': 'BRL',
                'expected_amount': '50,00',
                'amount_mode': 'installment',
                'expected_day': '10',
                'match_pattern': 'assinatura duplicada',
            },
            follow=True,
        )
        self.assertEqual(coll_resp.status_code, 200)
        self.assertIn(
            'Já existe outra regra com esse mesmo texto de reconhecimento neste cartão.',
            coll_resp.content.decode('utf-8'),
        )
        rule.refresh_from_db()
        self.assertEqual(rule.item_id, self.card.pk)

        # Valid edit: rename, change value, shrink 6x -> 3x, move to second_card
        upd_resp = self.client.post(
            edit_url,
            {
                'mes': '2027-02',
                'cartao': self.card.pk,
                'item_id': second_card.pk,
                'name': 'Notebook Novo',
                'currency_code': 'BRL',
                'expected_amount': '250,00',
                'amount_mode': 'installment',
                'total_installments': '3',
                'start_month': '2027-02',
                'expected_day': '18',
                'match_pattern': 'notebook novo',
            },
            follow=True,
        )
        self.assertEqual(upd_resp.status_code, 200)
        rule.refresh_from_db()
        self.assertEqual(rule.item_id, second_card.pk)
        self.assertEqual(rule.name, 'Notebook Novo')
        self.assertEqual(rule.expected_amount, Decimal('250.00'))
        self.assertEqual(rule.total_installments, 3)

        self.assertEqual(
            CardStatementCharge.objects.filter(
                item=self.card, recurring_rule=rule
            ).count(),
            0,
        )
        moved_charges = list(
            CardStatementCharge.objects.filter(
                item=second_card, recurring_rule=rule
            ).order_by('bill_month')
        )
        self.assertEqual(len(moved_charges), 3)
        self.assertEqual(
            [c.bill_month for c in moved_charges],
            [date(2027, 2, 1), date(2027, 3, 1), date(2027, 4, 1)],
        )
        self.assertTrue(all(c.amount == Decimal('250.00') for c in moved_charges))
        self.assertTrue(all(c.description == 'Notebook Novo' for c in moved_charges))

        # Cross-household access is blocked with 404
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(edit_url).status_code, 404)
        self.assertEqual(
            self.client.post(edit_url, {'item_id': second_card.pk, 'name': 'X'}).status_code,
            404,
        )

    def test_card_recurring_delete_removes_rule_and_forecasts_preserving_real_charges(self):
        other_user = User.objects.create_user(
            email='outro-delete@example.com',
            password='strong-password-123',
        )
        ensure_household_for_user(other_user)

        self.client.force_login(self.user)
        self.client.post(
            reverse('planner:card_recurring_create'),
            {
                'mes': '2027-01',
                'item_id': self.card.pk,
                'name': 'Compra Para Excluir',
                'currency_code': 'BRL',
                'expected_amount': '199,90',
                'amount_mode': 'installment',
                'total_installments': '4',
                'start_month': '2027-02',
                'expected_day': '12',
            },
        )
        rule = CardRecurringRule.objects.get(
            household=self.household,
            item=self.card,
            match_pattern='compra para excluir',
        )
        self.assertEqual(
            CardStatementCharge.objects.filter(recurring_rule=rule).count(), 4
        )
        real_charge = CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='real-keep-me',
            bill_month=date(2027, 2, 1),
            transaction_date=date(2027, 1, 12),
            description='SUPERMERCADO REAL',
            amount=Decimal('320.00'),
        )

        del_url = reverse('planner:card_recurring_delete', kwargs={'rule_id': rule.pk})

        # Cross-household POST returns 404 and preserves rule
        self.client.force_login(other_user)
        self.assertEqual(self.client.post(del_url, {'mes': '2027-02'}).status_code, 404)
        self.assertTrue(CardRecurringRule.objects.filter(pk=rule.pk).exists())

        # Owner deletes rule cleanly while preserving real charge
        self.client.force_login(self.user)
        resp = self.client.post(
            del_url,
            {'mes': '2027-02', 'cartao': self.card.pk},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(CardRecurringRule.objects.filter(pk=rule.pk).exists())
        self.assertEqual(
            CardStatementCharge.objects.filter(
                item=self.card, recurring_rule__isnull=False
            ).count(),
            0,
        )
        self.assertTrue(CardStatementCharge.objects.filter(pk=real_charge.pk).exists())

    def test_card_expenses_option1_layout_pagination_top5_and_modal(self):
        categories = [
            ('Supermercado', Decimal('500.00')),
            ('Restaurante', Decimal('400.00')),
            ('Transporte', Decimal('300.00')),
            ('Saúde', Decimal('250.00')),
            ('Lazer', Decimal('200.00')),
            ('Educação', Decimal('150.00')),
            ('Pets', Decimal('100.00')),
        ]
        # 16 charges spread across 7 categories (first 7 with distinct amounts, rest in Supermercado)
        for idx in range(16):
            if idx < len(categories):
                cat_name, amt = categories[idx]
            else:
                cat_name, amt = ('Supermercado', Decimal('20.00'))
            CardStatementCharge.objects.create(
                household=self.household,
                item=self.card,
                external_id=f'opt1-charge-{idx}',
                bill_month=date(2027, 1, 1),
                transaction_date=date(2026, 12, 10 + (idx % 16)),
                description=f'Compra {idx + 1}',
                category=cat_name,
                amount=amt,
            )

        for name, amt in (('ChatGPT Plus', Decimal('105.00')), ('Spotify', Decimal('21.90'))):
            CardRecurringRule.objects.create(
                household=self.household,
                item=self.card,
                name=name,
                match_pattern=name.lower(),
                expected_amount=amt,
                expected_day=15,
            )

        detail = build_card_expenses_detail(
            household=self.household,
            month=date(2027, 1, 1),
        )
        self.assertEqual(len(detail['top_categories']), 5)
        self.assertEqual(len(detail['extra_categories']), 2)
        self.assertEqual(detail['extra_categories_total'], Decimal('250.00'))
        self.assertEqual(detail['recurring_rules_active_count'], 2)
        self.assertEqual(detail['recurring_active_monthly_total'], Decimal('126.90'))
        self.assertEqual(len(detail['card_breakdown']), 1)
        self.assertEqual(len(detail['donut_segments']), 6)

        self.client.force_login(self.user)
        resp = self.client.get(reverse('planner:card_expenses'), {'mes': '2027-01'})
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        # Static cache-busting query string is present
        self.assertIn('planner.css?v=', html)
        self.assertIn('planner.js?v=', html)
        # New cockpit layout elements
        self.assertIn('fx-command', html)
        self.assertIn('fx-bento', html)
        self.assertIn('fx-donut', html)
        self.assertIn('fx-sub-row', html)
        self.assertIn('id="new-recurring-modal"', html)
        self.assertIn('data-open-modal="new-recurring-modal"', html)
        self.assertIn('+ Novo previsto', html)
        self.assertIn('Mostrar mais', html)
        self.assertIn('Ver todas (16)', html)
        self.assertEqual(html.count('data-extra-charge hidden'), 2)
        self.assertIn('Ver todas (+2)', html)
        self.assertIn('Outras (2)', html)
        self.assertIn('Previstos e assinaturas', html)
        self.assertIn('Editar', html)
        self.assertIn('Pausar', html)
        self.assertIn('Excluir', html)
        # Interactive popovers, sorting, donut filters, and charge inspector drawer
        for pop_id in (
            'pop-total',
            'pop-comp',
            'pop-cards',
            'pop-ledger',
            'pop-cats',
            'pop-subs',
        ):
            self.assertIn(f'id="{pop_id}"', html)
            self.assertIn(f'data-popover-target="{pop_id}"', html)
        self.assertIn('id="fx-charge-drawer"', html)
        self.assertIn('id="fx-sort-select"', html)
        self.assertIn('data-cat-key=', html)
        self.assertIn('data-amount="500.00"', html)
        self.assertIn('Transformar em assinatura prevista', html)
        self.assertNotRegex(html, r'(?i)\b(?:purple|violet)\b')

    def test_month_cockpit_renders_popovers_interactive_chart_and_donut(self):
        MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_self,
            name='Salário Mensal',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.FIXED,
            due_day=5,
            default_amount=Decimal('8000.00'),
            start_month=date(2026, 9, 1),
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=self.card,
            month=date(2027, 1, 1),
            amount=Decimal('1500.00'),
            is_paid=False,
        )
        self.client.force_login(self.user)
        resp = self.client.get(reverse('planner:month'), {'mes': '2027-01'})
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('mx-command', html)
        self.assertIn('mx-workspace', html)
        self.assertIn('mx-chart-col', html)
        self.assertIn('data-debt-key=', html)
        for pop_id in (
            'pop-m-surplus',
            'pop-m-remaining',
            'pop-m-cards',
            'pop-m-chart',
            'pop-m-breakdown',
            'pop-m-card-list',
            'pop-m-commitments',
            'pop-m-incomes',
        ):
            self.assertIn(f'id="{pop_id}"', html)
            self.assertIn(f'data-popover-target="{pop_id}"', html)
        self.assertNotRegex(html, r'(?i)\b(?:purple|violet)\b')

    def test_projection_cockpit_metrics_current_month_and_popovers(self):
        MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_self,
            name='Salário Mensal',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.INCOME_FIXED,
            due_day=5,
            default_amount=Decimal('5000.00'),
            start_month=date(2026, 9, 1),
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=self.card,
            month=date(2027, 1, 1),
            amount=Decimal('6500.00'),
            is_paid=False,
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=self.card,
            month=date(2027, 2, 1),
            amount=Decimal('2000.00'),
            is_paid=False,
        )

        # 6-month window highlights Jan/27 (index 0), NOT hardcoded index 2
        m6 = build_projection_matrix(
            household=self.household,
            start_month=date(2027, 1, 1),
            months_count=6,
            current_month=date(2027, 1, 1),
        )
        self.assertEqual(m6['current_col_index'], 0)
        self.assertTrue(m6['month_headers'][0]['is_current'])
        self.assertFalse(m6['month_headers'][2]['is_current'])
        self.assertEqual(m6['window_incomes_total'], Decimal('30000.00'))
        self.assertEqual(m6['window_expenses_total'], Decimal('8500.00'))
        self.assertEqual(m6['window_net_total'], Decimal('21500.00'))
        self.assertEqual(m6['peak_month']['key'], '2027-01')
        self.assertEqual(m6['turnaround_month']['key'], '2027-02')
        self.assertEqual(m6['positive_months_count'], 5)
        self.assertEqual(m6['negative_months_count'], 1)

        # 12-month window highlights current_month accurately
        m12 = build_projection_matrix(
            household=self.household,
            start_month=date(2027, 1, 1),
            months_count=12,
            current_month=date(2027, 1, 1),
        )
        self.assertEqual(m12['current_col_index'], 0)
        self.assertTrue(m12['chart_series'][0]['is_current'])
        self.assertFalse(m12['chart_series'][2]['is_current'])

        # 8-month view renders all executive sections & popovers
        self.client.force_login(self.user)
        resp = self.client.get(reverse('planner:projection'), {'mes': '2027-01'})
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        for label in (
            'Saldo acumulado (8 meses)',
            'Curva de entradas e saídas',
            'Saldo mês a mês',
            'Grade mensal de compromissos',
            'Grade mensal de entradas',
        ):
            self.assertIn(label, html)
        for pop_id in (
            'pop-p-net',
            'pop-p-relief',
            'pop-p-pulse',
            'pop-p-chart',
            'pop-p-ladder',
            'pop-p-matrix',
            'pop-p-incomes',
        ):
            self.assertIn(f'id="{pop_id}"', html)
            self.assertIn(f'data-popover-target="{pop_id}"', html)
        self.assertNotRegex(html, r'(?i)\b(?:purple|violet)\b')

        # Empty household handles zero items safely
        other_user = User.objects.create_user(
            email='vazio@example.com',
            password='strong-password-123',
        )
        empty_hh = ensure_household_for_user(other_user)
        empty_m = build_projection_matrix(
            household=empty_hh,
            start_month=date(2027, 1, 1),
            months_count=8,
            current_month=date(2027, 1, 1),
        )
        self.assertEqual(empty_m['window_incomes_total'], Decimal('0.00'))
        self.assertEqual(empty_m['window_expense_pct'], 0)
        self.assertEqual(empty_m['peak_drop_pct'], 0)
        self.assertIsNone(empty_m['turnaround_month'])

    def test_sync_status_endpoint_and_month_header_alert_and_projection_cue(self):
        from datetime import datetime
        from datetime import timezone as dt_tz

        other_user = User.objects.create_user(
            email='outro-sync@example.com',
            password='strong-password-123',
        )
        other_hh = ensure_household_for_user(other_user)
        sync_ts = datetime(2026, 12, 19, 17, 30, 0, tzinfo=dt_tz.utc)
        PluggyItem.objects.create(
            household=self.household,
            item_id='hh-self-item-1',
            connector_id=200,
            connector_name='MeuPluggy',
            status='UPDATED',
            last_synced_at=sync_ts,
        )
        PluggyItem.objects.create(
            household=other_hh,
            item_id='hh-other-item-1',
            connector_id=200,
            connector_name='MeuPluggy',
            status='UPDATED',
            last_synced_at=datetime(2026, 12, 20, 12, 0, 0, tzinfo=dt_tz.utc),
        )

        self.client.force_login(self.user)
        expected_count = PluggyItem.objects.filter(household=self.household).count()
        resp = self.client.get(reverse('planner:sync_status'))
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['items_count'], expected_count)
        self.assertEqual(data['last_synced_at'], sync_ts.isoformat())
        self.assertIn('às', data['last_synced_label'])

        # Pending recurring forecast shows minimalist "Projeção +R$" cue and escaped "às"
        rule = CardRecurringRule.objects.create(
            household=self.household,
            item=self.card,
            name='Anthropic Claude',
            match_pattern='anthropic claude',
            expected_amount=Decimal('110.00'),
            expected_day=18,
        )
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=3,
            sync_entry_totals=False,
        )
        self.assertTrue(rule.pk)
        home_html = self.client.get(
            reverse('planner:month'), {'mes': '2027-01'}
        ).content.decode('utf-8')
        self.assertIn('id="lar-sync-alert"', home_html)
        self.assertIn('Projeção +R$ 110,00', home_html)
        self.assertRegex(home_html, r'em 19/12 às \d{2}h\d{2}')
        self.assertNotRegex(home_html, r'às\d{4}h')

    def test_recurring_rules_month_scoped_and_skip_single_month(self):
        other_user = User.objects.create_user(
            email='outro-skip@example.com',
            password='strong-password-123',
        )
        ensure_household_for_user(other_user)

        monthly_sub = CardRecurringRule.objects.create(
            household=self.household,
            item=self.card,
            name='Claude Sub',
            match_pattern='claude sub',
            expected_amount=Decimal('110.00'),
            expected_day=18,
        )
        future_purchase = CardRecurringRule.objects.create(
            household=self.household,
            item=self.card,
            name='Entrada do Carro',
            match_pattern='entrada do carro',
            expected_amount=Decimal('223.00'),
            expected_day=6,
            start_month=date(2027, 2, 1),
            total_installments=10,
        )
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=4,
            sync_entry_totals=False,
        )

        # Jan/27 excludes future_purchase from main list and monthly total
        jan_detail = build_card_expenses_detail(
            household=self.household, month=date(2027, 1, 1)
        )
        self.assertEqual([r['rule'].pk for r in jan_detail['recurring_rules']], [monthly_sub.pk])
        self.assertEqual(
            [r['rule'].pk for r in jan_detail['scheduled_future_rules']],
            [future_purchase.pk],
        )
        self.assertEqual(jan_detail['recurring_active_monthly_total'], Decimal('110.00'))

        # Feb/27 includes both rules in main list and monthly total
        feb_detail = build_card_expenses_detail(
            household=self.household, month=date(2027, 2, 1)
        )
        self.assertEqual(
            {r['rule'].pk for r in feb_detail['recurring_rules']},
            {monthly_sub.pk, future_purchase.pk},
        )
        self.assertEqual(feb_detail['scheduled_future_rules'], [])
        self.assertEqual(feb_detail['recurring_active_monthly_total'], Decimal('333.00'))

        skip_url = reverse(
            'planner:card_recurring_skip_month', kwargs={'rule_id': monthly_sub.pk}
        )
        # Cross-household POST is blocked with 404
        self.client.force_login(other_user)
        self.assertEqual(
            self.client.post(skip_url, {'mes': '2027-01'}).status_code, 404
        )

        # Owner skips only Jan/27 -> Jan removed, Feb & Mar preserved
        self.client.force_login(self.user)
        resp = self.client.post(skip_url, {'mes': '2027-01', 'cartao': self.card.pk})
        self.assertEqual(resp.status_code, 302)
        monthly_sub.refresh_from_db()
        self.assertEqual(monthly_sub.skipped_months, ['2027-01'])
        self.assertFalse(
            CardStatementCharge.objects.filter(
                recurring_rule=monthly_sub, bill_month=date(2027, 1, 1)
            ).exists()
        )
        self.assertTrue(
            CardStatementCharge.objects.filter(
                recurring_rule=monthly_sub, bill_month=date(2027, 2, 1)
            ).exists()
        )
        self.assertTrue(
            CardStatementCharge.objects.filter(
                recurring_rule=monthly_sub, bill_month=date(2027, 3, 1)
            ).exists()
        )

        # Re-reconciling must NOT resurrect skipped Jan/27
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2027, 1, 1),
            months_ahead=4,
            sync_entry_totals=False,
        )
        self.assertFalse(
            CardStatementCharge.objects.filter(
                recurring_rule=monthly_sub, bill_month=date(2027, 1, 1)
            ).exists()
        )
        jan_html = self.client.get(
            reverse('planner:card_expenses'), {'mes': '2027-01'}
        ).content.decode('utf-8')
        self.assertIn('Retirado deste mês', jan_html)
        self.assertIn('Agendados para próximos meses (1)', jan_html)

        # Posting again restores Jan/27 cleanly
        self.client.post(skip_url, {'mes': '2027-01', 'cartao': self.card.pk})
        monthly_sub.refresh_from_db()
        self.assertEqual(monthly_sub.skipped_months, [])
        self.assertTrue(
            CardStatementCharge.objects.filter(
                recurring_rule=monthly_sub, bill_month=date(2027, 1, 1)
            ).exists()
        )

    def test_cards_and_connections_cockpits_and_header_bell(self):
        self.client.force_login(self.user)

        cards_resp = self.client.get(reverse('planner:cards'), {'mes': '2027-01'})
        self.assertEqual(cards_resp.status_code, 200)
        cards_html = cards_resp.content.decode('utf-8')
        self.assertIn('id="lar-sync-bell"', cards_html)
        self.assertIn('id="lar-sync-dropdown"', cards_html)
        self.assertIn('cx-command', cards_html)
        for pop_id in (
            'pop-c-open',
            'pop-c-future',
            'pop-c-debts',
            'pop-c-debts-table',
        ):
            self.assertIn(f'id="{pop_id}"', cards_html)
            self.assertIn(f'data-popover-target="{pop_id}"', cards_html)
        self.assertNotRegex(cards_html, r'(?i)\b(?:purple|violet)\b')

        conn_resp = self.client.get(reverse('planner:connections'))
        self.assertEqual(conn_resp.status_code, 200)
        conn_html = conn_resp.content.decode('utf-8')
        self.assertIn('id="lar-sync-bell"', conn_html)
        self.assertIn('nx-command', conn_html)
        self.assertIn('data-sync-form', conn_html)
        for pop_id in (
            'pop-n-openfinance',
            'pop-n-webhook',
            'pop-n-channels',
            'pop-n-self',
            'pop-n-spouse',
        ):
            self.assertIn(f'id="{pop_id}"', conn_html)
            self.assertIn(f'data-popover-target="{pop_id}"', conn_html)
        self.assertNotRegex(conn_html, r'(?i)\b(?:purple|violet)\b')

    def test_wallet_decks_two_column_cockpit_and_month_tiles(self):
        owner_spouse = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SPOUSE
        )
        spouse_card = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=owner_spouse,
            name='Cartão Ericka Nubank',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=10,
            default_amount=Decimal('500.00'),
            start_month=date(2026, 9, 1),
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='deck-top-charge-1',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 18),
            description='Supermercado Exemplo',
            category='Groceries',
            amount=Decimal('248.95'),
        )
        self.card.credit_limit = Decimal('5000.00')
        self.card.available_credit_limit = Decimal('3000.00')
        self.card.save(update_fields=['credit_limit', 'available_credit_limit'])
        MonthlyEntry.objects.create(
            household=self.household,
            item=self.card,
            month=date(2027, 1, 1),
            amount=Decimal('248.95'),
            is_paid=False,
        )

        cards_ctx = build_cards_and_debts(
            household=self.household, month=date(2027, 1, 1)
        )
        self.assertEqual(cards_ctx['month_short_label'], 'Jan/27')
        self.assertTrue(cards_ctx['owner_share_rows'])
        self.assertTrue(cards_ctx['card_calendar_events'])
        # Only Eu has limits -> duplicate Eu card omitted when viewing all owners
        self.assertEqual(
            [g['owner_param'] for g in cards_ctx['limits_display_owners']], ['spouse']
        )
        self.assertEqual(cards_ctx['limits_single_owner_note'], 'Limite de Eu')

        self_cards = cards_ctx['cards_by_owner']['Eu']
        self.assertTrue(all('skin' in c and 'top_charges' in c for c in self_cards))
        self.assertEqual(
            self_cards[0]['top_charges'][0]['description'], 'Supermercado Exemplo'
        )
        self.assertTrue(
            any(c['item'].pk == spouse_card.pk for c in cards_ctx['cards_by_owner']['Esposa'])
        )

        month_ctx = build_month_snapshot(
            household=self.household, month=date(2027, 1, 1)
        )
        self.assertEqual(month_ctx['month_short_label'], 'Jan/27')
        deck_owners = [d['owner_name'] for d in month_ctx['month_card_decks']]
        self.assertEqual(deck_owners, ['Eu', 'Esposa'])

        self.client.force_login(self.user)
        cards_html = self.client.get(
            reverse('planner:cards'), {'mes': '2027-01'}
        ).content.decode('utf-8')
        for marker in (
            'cx-workspace',
            'cx-lux-split',
            'cx-lux-detail',
            'Supermercado Exemplo',
            'Peso por titular',
            'Agenda dos cartões',
        ):
            self.assertIn(marker, cards_html)
        self.assertNotRegex(cards_html, r'(?i)\b(?:purple|violet)\b')

        month_html = self.client.get(
            reverse('planner:month'), {'mes': '2027-01'}
        ).content.decode('utf-8')
        for marker in ('mx-card-deck', 'mx-debt-grid', 'mx-debt-tile'):
            self.assertIn(marker, month_html)
        self.assertNotRegex(month_html, r'(?i)\b(?:purple|violet)\b')

    def test_projection_month_and_faturas_hide_past_months_before_current(self):
        self.client.force_login(self.user)
        with mock.patch(
            'planner.services.timezone.localdate', return_value=date(2026, 12, 19)
        ):
            proj_resp = self.client.get(reverse('planner:projection'), {'mes': '2026-12'})
            self.assertEqual(proj_resp.status_code, 200)
            proj_html = proj_resp.content.decode('utf-8')
            self.assertIn('Dez/26', proj_html)
            self.assertNotIn('Out/26', proj_html)
            self.assertNotIn('Nov/26', proj_html)

            dec_snap = build_month_snapshot(
                household=self.household, month=date(2026, 12, 1)
            )
            dec_keys = [p['key'] for p in dec_snap['month_pills']]
            self.assertEqual(dec_keys[0], '2026-12')
            self.assertNotIn('2026-10', dec_keys)
            self.assertNotIn('2026-11', dec_keys)

            jan_snap = build_month_snapshot(
                household=self.household, month=date(2027, 1, 1)
            )
            jan_keys = [p['key'] for p in jan_snap['month_pills']]
            self.assertEqual(jan_keys[0], '2026-12')
            self.assertNotIn('2026-10', jan_keys)
            self.assertNotIn('2026-11', jan_keys)

            exp_ctx = build_card_expenses_detail(
                household=self.household, month=date(2026, 12, 1)
            )
            exp_keys = [p['key'] for p in exp_ctx['month_pills']]
            self.assertEqual(exp_keys[0], '2026-12')
            self.assertNotIn('2026-10', exp_keys)
            self.assertNotIn('2026-11', exp_keys)

    def test_month_card_future_series_includes_pending_recurring_forecasts(self):
        spouse_owner = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SPOUSE
        )
        self_card = MonthlyPlanItem.objects.create(
            household=self.household,
            financial_owner=self.owner_self,
            created_by=self.user,
            name='Inter (GOLD)',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            default_amount=Decimal('500.00'),
            start_month=date(2027, 1, 1),
        )
        spouse_card = MonthlyPlanItem.objects.create(
            household=self.household,
            financial_owner=spouse_owner,
            created_by=self.user,
            name='Nubank (platinum)',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            default_amount=Decimal('1000.00'),
            start_month=date(2027, 1, 1),
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=self_card,
            month=date(2027, 1, 1),
            amount=Decimal('500.00'),
            is_paid=False,
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=spouse_card,
            month=date(2027, 1, 1),
            amount=Decimal('1000.00'),
            is_paid=False,
        )
        rule_self = CardRecurringRule.objects.create(
            household=self.household,
            item=self_card,
            name='OpenAI',
            match_pattern='OPENAI',
            expected_amount=Decimal('100.00'),
            expected_day=20,
            start_month=date(2027, 1, 1),
        )
        rule_spouse = CardRecurringRule.objects.create(
            household=self.household,
            item=spouse_card,
            name='Academia',
            match_pattern='ACADEMIA',
            expected_amount=Decimal('150.00'),
            expected_day=25,
            start_month=date(2027, 1, 1),
        )
        for m in (date(2027, 1, 1), date(2027, 2, 1), date(2027, 3, 1)):
            CardStatementCharge.objects.create(
                household=self.household,
                item=self_card,
                recurring_rule=rule_self,
                external_id=f'rec-self-{m:%Y-%m}',
                bill_month=m,
                transaction_date=m.replace(day=20),
                description='OpenAI',
                amount=Decimal('100.00'),
                is_projected=True,
            )
            CardStatementCharge.objects.create(
                household=self.household,
                item=spouse_card,
                recurring_rule=rule_spouse,
                external_id=f'rec-spouse-{m:%Y-%m}',
                bill_month=m,
                transaction_date=m.replace(day=25),
                description='Academia',
                amount=Decimal('150.00'),
                is_projected=True,
            )

        snap_all = build_month_snapshot(
            household=self.household, month=date(2027, 1, 1), owner_param='all'
        )
        jan, fev, mar = snap_all['card_future_series'][:3]
        self.assertEqual(jan['bill_total'], Decimal('1500.00'))
        self.assertEqual(jan['forecast_total'], Decimal('250.00'))
        self.assertEqual(jan['total'], Decimal('1750.00'))
        self.assertEqual(jan['short_total'], '1,8k')
        self.assertEqual(fev['forecast_total'], Decimal('250.00'))
        self.assertEqual(fev['total'], Decimal('1750.00'))
        self.assertEqual(mar['forecast_total'], Decimal('250.00'))

        snap_self = build_month_snapshot(
            household=self.household, month=date(2027, 1, 1), owner_param='self'
        )
        self.assertEqual(snap_self['card_future_series'][0]['bill_total'], Decimal('500.00'))
        self.assertEqual(snap_self['card_future_series'][0]['forecast_total'], Decimal('100.00'))
        self.assertEqual(snap_self['card_future_series'][0]['total'], Decimal('600.00'))
        self.assertEqual(snap_self['card_future_series'][0]['short_total'], '600')

        snap_spouse = build_month_snapshot(
            household=self.household, month=date(2027, 1, 1), owner_param='spouse'
        )
        self.assertEqual(snap_spouse['card_future_series'][0]['total'], Decimal('1150.00'))
        self.assertEqual(snap_spouse['card_future_series'][0]['short_total'], '1,2k')

        self.client.force_login(self.user)
        html = self.client.get(
            reverse('planner:month'), {'mes': '2027-01', 'owner': 'spouse'}
        ).content.decode('utf-8')
        self.assertIn('?mes=2027-01&owner=spouse', html)
        self.assertIn('mx-mc-val', html)
        self.assertIn('1,2k', html)

    def test_card_expenses_owner_filter_all_self_spouse_and_owner_badges(self):
        spouse_owner = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SPOUSE
        )
        other_hh = Household.objects.create(name='Outro Lar Isolado')
        other_owner = FinancialOwner.objects.create(
            household=other_hh, name='Eu', type=FinancialOwner.SELF
        )
        other_card = MonthlyPlanItem.objects.create(
            household=other_hh,
            financial_owner=other_owner,
            created_by=self.user,
            name='Card Externo',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            default_amount=Decimal('999.00'),
            start_month=date(2027, 1, 1),
        )
        CardStatementCharge.objects.create(
            household=other_hh,
            item=other_card,
            external_id='ext-other-hh',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2027, 1, 5),
            description='Compra Outro Lar',
            category='Outros',
            amount=Decimal('999.00'),
        )

        self_card = MonthlyPlanItem.objects.create(
            household=self.household,
            financial_owner=self.owner_self,
            created_by=self.user,
            name='Inter (GOLD)',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            default_amount=Decimal('200.00'),
            start_month=date(2027, 1, 1),
        )
        spouse_card = MonthlyPlanItem.objects.create(
            household=self.household,
            financial_owner=spouse_owner,
            created_by=self.user,
            name='Inter (GOLD)',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            default_amount=Decimal('300.00'),
            start_month=date(2027, 1, 1),
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self_card,
            external_id='ext-self-1',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2027, 1, 10),
            description='Compra Eu',
            category='Tech',
            amount=Decimal('200.00'),
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=spouse_card,
            external_id='ext-spouse-1',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2027, 1, 12),
            description='Compra Esposa',
            category='Moda',
            amount=Decimal('300.00'),
        )
        rule_self = CardRecurringRule.objects.create(
            household=self.household,
            item=self_card,
            name='Regra Eu',
            match_pattern='REGRA EU',
            expected_amount=Decimal('50.00'),
            expected_day=15,
            start_month=date(2027, 1, 1),
        )
        CardRecurringRule.objects.create(
            household=self.household,
            item=spouse_card,
            name='Regra Esposa',
            match_pattern='REGRA ESPOSA',
            expected_amount=Decimal('80.00'),
            expected_day=18,
            start_month=date(2027, 1, 1),
        )

        self.client.force_login(self.user)

        # ALL: both cards combined + owner badges visible + no other household leak
        all_resp = self.client.get(
            reverse('planner:card_expenses'), {'mes': '2027-01', 'owner': 'all'}
        )
        self.assertEqual(all_resp.status_code, 200)
        all_html = all_resp.content.decode('utf-8')
        self.assertIn('Compra Eu', all_html)
        self.assertIn('Compra Esposa', all_html)
        self.assertIn('Regra Eu', all_html)
        self.assertIn('Regra Esposa', all_html)
        self.assertIn('fx-tile-owner is-self', all_html)
        self.assertIn('fx-tile-owner is-spouse', all_html)
        self.assertNotIn('Compra Outro Lar', all_html)
        self.assertEqual(
            all_resp.context['projected_month_total'], Decimal('500.00')
        )

        # SELF: only self card/charges/categories/rules
        self_resp = self.client.get(
            reverse('planner:card_expenses'),
            {'mes': '2027-01', 'owner': 'self', 'cartao': spouse_card.pk},
        )
        self.assertEqual(self_resp.status_code, 200)
        self.assertIsNone(self_resp.context['selected_card'])
        self.assertEqual(
            self_resp.context['projected_month_total'], Decimal('200.00')
        )
        self_html = self_resp.content.decode('utf-8')
        self.assertIn('Compra Eu', self_html)
        self.assertNotIn('Compra Esposa', self_html)
        self.assertIn('Regra Eu', self_html)
        self.assertNotIn('Regra Esposa', self_html)

        # SPOUSE: only spouse card/charges/categories/rules
        spouse_resp = self.client.get(
            reverse('planner:card_expenses'), {'mes': '2027-01', 'owner': 'spouse'}
        )
        self.assertEqual(spouse_resp.status_code, 200)
        self.assertEqual(
            spouse_resp.context['projected_month_total'], Decimal('300.00')
        )
        spouse_html = spouse_resp.content.decode('utf-8')
        self.assertIn('Compra Esposa', spouse_html)
        self.assertNotIn('Compra Eu', spouse_html)
        self.assertIn('Regra Esposa', spouse_html)
        self.assertNotIn('Regra Eu', spouse_html)

        # Redirect preserves owner param on toggle
        toggle_resp = self.client.post(
            reverse('planner:card_recurring_toggle', kwargs={'rule_id': rule_self.pk}),
            {'mes': '2027-01', 'owner': 'self'},
        )
        self.assertEqual(toggle_resp.status_code, 302)
        self.assertIn('owner=self', toggle_resp['Location'])

    def test_auto_detection_skips_series_missing_previous_month(self):
        # Open cycle: Dec/2026 -> previous billing month is Nov/2026.
        for month_num in (6, 7, 8, 9, 10):
            CardStatementCharge.objects.create(
                household=self.household,
                item=self.card,
                external_id=f'stopped-{month_num}',
                bill_month=date(2026, month_num, 1),
                transaction_date=date(2026, month_num, 10),
                description='STREAMING PARADO',
                amount=Decimal('49.90'),
            )
        # Unrelated real charge in Nov/2026 so Nov history exists
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='nov-other',
            bill_month=date(2026, 11, 1),
            transaction_date=date(2026, 11, 5),
            description='SUPERMERCADO QUALQUER',
            amount=Decimal('120.00'),
        )
        # Active merchant charged in Oct and Nov
        for month_num in (10, 11):
            CardStatementCharge.objects.create(
                household=self.household,
                item=self.card,
                external_id=f'active-{month_num}',
                bill_month=date(2026, month_num, 1),
                transaction_date=date(2026, month_num, 12),
                description='OPENAI CHATGPT',
                amount=Decimal('100.00'),
            )

        rules = detect_recurring_rules_for_card(
            household=self.household,
            plan_item=self.card,
            reference_month=date(2026, 12, 15),
            open_cycle_month=date(2026, 12, 1),
        )
        patterns = {r.match_pattern for r in rules}
        self.assertIn('openai chatgpt', patterns)
        self.assertNotIn('streaming parado', patterns)

    def test_existing_auto_rule_deactivates_and_clears_forecasts_when_previous_month_missed(self):
        # Historical charges Jun..Oct only (missed Nov)
        for month_num in (6, 7, 8, 9, 10):
            CardStatementCharge.objects.create(
                household=self.household,
                item=self.card,
                external_id=f'stale-{month_num}',
                bill_month=date(2026, month_num, 1),
                transaction_date=date(2026, month_num, 10),
                description='CLUBE ANTIGO',
                amount=Decimal('39.90'),
            )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='nov-real',
            bill_month=date(2026, 11, 1),
            transaction_date=date(2026, 11, 8),
            description='PADARIA CENTRAL',
            amount=Decimal('25.00'),
        )
        auto_rule = CardRecurringRule.objects.create(
            household=self.household,
            item=self.card,
            name='Clube Antigo',
            match_pattern='clube antigo',
            expected_amount=Decimal('39.90'),
            expected_day=10,
            auto_detected=True,
            is_active=True,
            is_dismissed=False,
        )
        manual_rule = CardRecurringRule.objects.create(
            household=self.household,
            item=self.card,
            name='Regra Manual',
            match_pattern='regra manual',
            expected_amount=Decimal('75.00'),
            expected_day=15,
            auto_detected=False,
            is_active=True,
            is_dismissed=False,
        )
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2026, 12, 1),
            months_ahead=3,
            sync_entry_totals=False,
        )
        self.assertTrue(
            CardStatementCharge.objects.filter(
                recurring_rule=auto_rule, bill_month=date(2026, 12, 1)
            ).exists()
        )

        # Re-run detection + reconcile for Dec/2026 (prev month Nov/2026 missed Clube Antigo)
        detect_recurring_rules_for_card(
            household=self.household,
            plan_item=self.card,
            reference_month=date(2026, 12, 15),
            open_cycle_month=date(2026, 12, 1),
        )
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=self.card,
            open_cycle_month=date(2026, 12, 1),
            months_ahead=3,
            sync_entry_totals=False,
        )

        auto_rule.refresh_from_db()
        manual_rule.refresh_from_db()
        self.assertFalse(auto_rule.is_active)
        self.assertFalse(auto_rule.is_dismissed)
        self.assertTrue(manual_rule.is_active)
        self.assertFalse(
            CardStatementCharge.objects.filter(recurring_rule=auto_rule).exists()
        )
        self.assertTrue(
            CardStatementCharge.objects.filter(
                recurring_rule=manual_rule, bill_month=date(2026, 12, 1)
            ).exists()
        )

        detail = build_card_expenses_detail(
            household=self.household, month=date(2026, 12, 1)
        )
        rule_ids = {r['rule'].pk for r in detail['recurring_rules']}
        self.assertNotIn(auto_rule.pk, rule_ids)
        self.assertIn(manual_rule.pk, rule_ids)

        # Reactivates automatically if charged again in Dec/2026 and Jan/2027 (open cycle Feb/2027)
        for m in (date(2026, 12, 1), date(2027, 1, 1)):
            CardStatementCharge.objects.create(
                household=self.household,
                item=self.card,
                external_id=f'back-{m:%Y-%m}',
                bill_month=m,
                transaction_date=m.replace(day=10),
                description='CLUBE ANTIGO',
                amount=Decimal('39.90'),
            )
        detect_recurring_rules_for_card(
            household=self.household,
            plan_item=self.card,
            reference_month=date(2027, 1, 20),
            open_cycle_month=date(2027, 2, 1),
        )
        auto_rule.refresh_from_db()
        self.assertTrue(auto_rule.is_active)

    def test_open_cycle_jan_requires_dec_not_nov_for_auto_detection(self):
        MonthlyEntry.objects.create(
            household=self.household,
            item=self.card,
            month=date(2026, 12, 1),
            amount=Decimal('300.00'),
            is_paid=True,
        )
        for month_num in (10, 11):
            CardStatementCharge.objects.create(
                household=self.household,
                item=self.card,
                external_id=f'old-sub-{month_num}',
                bill_month=date(2026, month_num, 1),
                transaction_date=date(2026, month_num, 15),
                description='NETFLIX',
                amount=Decimal('59.90'),
            )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='dec-other',
            bill_month=date(2026, 12, 1),
            transaction_date=date(2026, 12, 5),
            description='FARMACIA',
            amount=Decimal('40.00'),
        )

        rules = detect_recurring_rules_for_card(
            household=self.household,
            plan_item=self.card,
            reference_month=date(2026, 12, 24),
            open_cycle_month=date(2027, 1, 1),
        )
        self.assertEqual(rules, [])

    def test_planner_ask_api_requires_token_validates_payload_and_returns_reply(self):
        url = reverse('planner-ask')
        self.assertEqual(
            self.client.post(
                url, {'message': 'quanto falta pagar?'}, content_type='application/json'
            ).status_code,
            401,
        )

        token_env = {'LAR_FINANCE_API_TOKEN': 'synthetic-shortcut-token-1'}
        headers = {'HTTP_AUTHORIZATION': 'Bearer synthetic-shortcut-token-1'}
        with mock.patch.dict('os.environ', token_env, clear=False):
            empty_resp = self.client.post(
                url, {'message': '   '}, content_type='application/json', **headers
            )
            self.assertEqual(empty_resp.status_code, 400)

            too_long_resp = self.client.post(
                url,
                {'message': 'a' * 1001},
                content_type='application/json',
                **headers,
            )
            self.assertEqual(too_long_resp.status_code, 400)

            fake_result = {
                'answer': 'Faltam R$ 150,00 para pagar.',
                'mode': 'local',
                'model': None,
                'sources': [],
                'actions': [],
                'tools_used': ['get_month_summary'],
            }
            with mock.patch(
                'api.planner_views.run_assistant_turn', return_value=fake_result
            ) as mock_turn:
                ok_resp = self.client.post(
                    url,
                    {'message': 'quanto falta pagar este mes?', 'month': '2027-01'},
                    content_type='application/json',
                    **headers,
                )
                self.assertEqual(ok_resp.status_code, 200)
                payload = ok_resp.json()
                self.assertEqual(payload['answer'], 'Faltam R$ 150,00 para pagar.')
                self.assertEqual(payload['mode'], 'local')
                mock_turn.assert_called_once()
                self.assertEqual(mock_turn.call_args.kwargs['month_key'], '2027-01')

                alias_resp = self.client.post(
                    url,
                    {'text': 'quanto falta pagar?'},
                    content_type='application/json',
                    **headers,
                )
                self.assertEqual(alias_resp.status_code, 200)
                self.assertIn('answer', alias_resp.json())

    def test_pwa_manifest_and_apple_meta_tags_present(self):
        import json
        from pathlib import Path

        from django.conf import settings

        manifest_path = Path(settings.BASE_DIR) / 'static' / 'manifest.webmanifest'
        self.assertTrue(manifest_path.exists())
        data = json.loads(manifest_path.read_text(encoding='utf-8'))
        self.assertEqual(data['display'], 'standalone')
        self.assertEqual(data['theme_color'], '#1A1B1E')
        self.assertEqual(data['start_url'], '/plano/')
        self.assertGreaterEqual(len(data['icons']), 3)
        for icon in data['icons']:
            rel = icon['src'].removeprefix('/static/')
            self.assertTrue((Path(settings.BASE_DIR) / 'static' / rel).exists(), rel)

        login_html = self.client.get(reverse('users:login')).content.decode('utf-8')
        self.client.force_login(self.user)
        home_html = self.client.get(reverse('planner:month')).content.decode('utf-8')
        for html in (login_html, home_html):
            self.assertIn('manifest.webmanifest', html)
            self.assertIn('apple-mobile-web-app-capable', html)
            self.assertIn('apple-mobile-web-app-title', html)
            self.assertIn('#1A1B1E', html)

    def test_mobile_pwa_safe_area_topbar_and_floating_nav(self):
        import re
        from pathlib import Path

        from django.conf import settings

        self.client.force_login(self.user)
        home_html = self.client.get(reverse('planner:month')).content.decode('utf-8')
        self.assertIn('<meta name="theme-color" content="#1A1B1E">', home_html)
        header = home_html.split('<header class="p-topbar">', 1)[1].split('</header>', 1)[0]
        self.assertNotIn('p-mob-conn-btn', header)
        self.assertIn('class="p-btn-cmd"', header)
        self.assertIn('aria-label="Novo lançamento"', header)
        self.assertIn('id="lar-sync-bell"', header)
        dropdown = header.split('id="lar-sync-dropdown"', 1)[1]
        foot = dropdown.split('class="p-bell-foot"', 1)[1].split('</div>', 1)[0]
        self.assertIn('id="lar-bell-reload"', foot)
        self.assertIn(f'href="{reverse("planner:connections")}', foot)
        self.assertIn('Gerenciar conexões', foot)
        self.assertIn(' · 1 banco</span>', foot)
        self.assertIn('Sair da conta', foot)
        self.assertNotIn('p-logout-form', foot)
        for section, form_class in ((foot, 'p-bell-logout-form'), (header, 'p-logout-form')):
            form = section.split(f'<form class="{form_class}"', 1)[1].split('</form>', 1)[0]
            self.assertIn('method="post"', form)
            self.assertIn(f'action="{reverse("users:logout")}"', form)
            self.assertIn('name="csrfmiddlewaretoken"', form)
            self.assertIn('type="submit"', form)
        self.assertIn('p-logout-icon', header)
        self.assertIn('p-logout-label', header)

        mobile_nav = home_html.split('class="p-mobile-nav"', 1)[1].split('</nav>', 1)[0]
        self.assertEqual(
            re.findall(r'<span>([^<]+)</span>', mobile_nav),
            ['Mês', 'Projeção', 'Cartões', 'Faturas', 'Categorias'],
        )
        self.assertIn(f'href="{reverse("planner:categories_hub")}', mobile_nav)
        self.assertIn('class="p-mobile-nav-badge num" data-ct-badge', mobile_nav)

        static = Path(settings.BASE_DIR) / 'static'
        js = (static / 'js' / 'planner.js').read_text(encoding='utf-8')
        css = (static / 'css' / 'planner.css').read_text(encoding='utf-8')
        self.assertIn("querySelectorAll('[data-ct-badge]')", js)
        self.assertNotIn('.p-mob-conn', css)
        self.assertRegex(css, r'\.p-logout-form\s*\{\s*display: inline;')
        self.assertRegex(css, r'\.p-bell-logout-form[^{]*\{\s*display: none;')
        self.assertRegex(css, r'\.p-ptr\s*\{\s*display: none;')

        mobile_rules = css.split('@media (max-width: 899px) {\n  html {', 1)[1]
        mobile = mobile_rules.split('\n}', 1)[0]
        self.assertIn('background: var(--p-stone);', mobile.split('}', 1)[0])
        self.assertRegex(mobile, r'body\s*\{\s*background: var\(--p-stone\);')
        topbar = mobile.split('.p-topbar {', 1)[1].split('}', 1)[0]
        for rule in (
            'background: rgba(230, 228, 223, 0.88);',
            '-webkit-backdrop-filter: blur(22px) saturate(160%);',
            'backdrop-filter: blur(22px) saturate(160%);',
            'border-bottom: 1px solid rgba(26, 27, 30, 0.08);',
            'box-shadow: 0 1px 0 rgba(255, 255, 255, 0.55) inset;',
            'min-height: calc(56px + env(safe-area-inset-top));',
            'padding: calc(env(safe-area-inset-top) + 10px) 16px 10px;',
        ):
            self.assertIn(rule, topbar)
        self.assertIn(
            'padding: calc(68px + env(safe-area-inset-top)) 14px calc(98px + env(safe-area-inset-bottom));',
            mobile,
        )
        self.assertRegex(mobile, r'\.p-brand\s*\{\s*color: var\(--p-ink\);')
        self.assertIn('background: rgba(250, 249, 246, 0.92);', mobile)
        compact = mobile_rules.rsplit('@media (max-width: 360px)', 1)[1].split('\n}', 1)[0]
        for rules, size, gap in ((mobile, 38, 8), (compact, 34, 6)):
            self.assertRegex(rules, rf'\.p-top-actions\s*\{{\s*gap: {gap}px;')
            for button in ('p-btn-cmd', 'p-btn-primary', 'p-bell-btn'):
                self.assertRegex(
                    rules,
                    rf'\.p-top-actions \.{button}' r'[^{]*\{\s*'
                    rf'width: {size}px;\s*height: {size}px;',
                )
        self.assertNotRegex(mobile_rules, r'\.p-btn-text-short\s*\{\s*display: inline;')
        self.assertRegex(mobile, r'\.p-logout-form\s*\{\s*display: none;')
        self.assertRegex(mobile, r'\.p-bell-logout-form\s*\{\s*display: block;')
        self.assertIn('top: calc(64px + env(safe-area-inset-top));', mobile)
        dock = mobile.split('.p-mobile-nav {', 1)[1].split('}', 1)[0]
        self.assertIn('bottom: calc(10px + env(safe-area-inset-bottom));', dock)
        self.assertIn('border-radius: 999px;', dock)
        badge = mobile.split('.p-mobile-nav-badge {', 1)[1].split('}', 1)[0]
        self.assertIn('background: var(--p-bronze-bright);', badge)

        self.assertIn(
            'id="lar-ptr" class="p-ptr" role="status" aria-live="polite" aria-hidden="true"',
            home_html,
        )
        self.assertIn('Puxe para atualizar', home_html)
        self.assertIn('.p-ptr {', mobile)
        self.assertIn('top: calc(env(safe-area-inset-top) + 60px);', mobile)
        self.assertIn('function initPullToRefresh()', js)
        self.assertIn('initPullToRefresh();', js)
        for state in ('is-pulling', 'is-ready', 'is-refreshing'):
            self.assertIn(f'.p-ptr.{state}', mobile)
            self.assertIn(f"'{state}'", js)
        for text in ('Solte para atualizar', 'Atualizando...', 'window.location.reload()'):
            self.assertIn(text, js)

        styles = re.sub(r'/\*.*?\*/', '', css, flags=re.DOTALL)
        for source in (home_html, styles, js):
            self.assertNotIn('--p-mineral', source)
            self.assertNotRegex(source, r'(?i)purple|violet|magenta|#(?:820ad1|7c3aed|8b5cf6|a855f7|6d28d9)')

        # Guard against unscoped mobile .p-btn-primary rules crushing action buttons into circles
        self.assertNotRegex(
            mobile_rules,
            r'(?<!\.p-top-actions )\.p-btn-primary\s*\{[^}]*width:\s*3[26]px',
        )
        self.assertNotRegex(
            mobile_rules,
            r'(?<!\.p-top-actions )\.p-btn-primary\s*\{[^}]*border-radius:\s*999px',
        )
        self.assertRegex(
            mobile,
            r'\.fx-drawer-hero\s*\{[^}]*env\(safe-area-inset-top\)',
        )
        self.assertRegex(
            mobile_rules,
            r'\.p-modal-foot\s*\{[^}]*flex-wrap:\s*wrap',
        )

    def test_credit_limits_by_card_and_owner_on_all_main_pages(self):
        from planner.services import build_card_limits_summary

        owner_self = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        owner_spouse = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SPOUSE
        )

        # Configure self primary card (free: 3500.00)
        self.card.credit_limit = Decimal('5000.00')
        self.card.available_credit_limit = Decimal('3500.00')
        self.card.save(update_fields=['credit_limit', 'available_credit_limit'])

        # Second self card with higher free limit (free: 4200.00) -> should sort first for Eu
        self_card_2 = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=owner_self,
            name='Cartão Inter Gold',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=10,
            default_amount=Decimal('0.00'),
            credit_limit=Decimal('6000.00'),
            available_credit_limit=Decimal('4200.00'),
            start_month=date(2026, 12, 1),
        )
        # Spouse card with live limit (free: 2800.00)
        spouse_card = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=owner_spouse,
            name='Cartão Esposa Platinum',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=15,
            default_amount=Decimal('0.00'),
            credit_limit=Decimal('4000.00'),
            available_credit_limit=Decimal('2800.00'),
            start_month=date(2026, 12, 1),
        )

        # Isolated household card MUST NOT leak into totals
        other_user = User.objects.create_user(
            email='outro@example.com',
            password='strong-password-123',
        )
        other_household = ensure_household_for_user(other_user)
        other_owner = FinancialOwner.objects.get(
            household=other_household, type=FinancialOwner.SELF
        )
        MonthlyPlanItem.objects.create(
            household=other_household,
            created_by=other_user,
            financial_owner=other_owner,
            name='Cartão Externo Isolado',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=20,
            default_amount=Decimal('0.00'),
            credit_limit=Decimal('99999.00'),
            available_credit_limit=Decimal('99999.00'),
            start_month=date(2026, 12, 1),
        )

        target = date(2027, 1, 1)
        summary = build_card_limits_summary(
            household=self.household,
            card_items=[self.card, self_card_2, spouse_card],
            target=target,
            entries={},
        )
        self.assertEqual(summary['total']['credit_limit'], Decimal('15000.00'))
        self.assertEqual(summary['total']['used_amount'], Decimal('4500.00'))
        self.assertEqual(summary['total']['free_after_forecast'], Decimal('10500.00'))

        # Sorted by owner (Eu -> Esposa) then free_after_forecast DESC
        self.assertEqual(
            [c['id'] for c in summary['by_card']],
            [self_card_2.pk, self.card.pk, spouse_card.pk],
        )
        by_owner = {g['owner_param']: g for g in summary['by_owner']}
        self.assertEqual(by_owner['self']['credit_limit'], Decimal('11000.00'))
        self.assertEqual(by_owner['self']['free_after_forecast'], Decimal('7700.00'))
        self.assertEqual(len(by_owner['self']['cards']), 2)
        self.assertEqual(by_owner['spouse']['credit_limit'], Decimal('4000.00'))
        self.assertEqual(by_owner['spouse']['free_after_forecast'], Decimal('2800.00'))
        self.assertEqual(len(by_owner['spouse']['cards']), 1)

        # Projection and card expenses contexts expose enriched limits
        proj_ctx = build_projection_matrix(household=self.household, start_month=target)
        self.assertEqual(
            proj_ctx['card_limits']['total']['free_after_forecast'],
            Decimal('10500.00'),
        )
        exp_ctx = build_card_expenses_detail(household=self.household, month=target)
        self.assertEqual(
            exp_ctx['card_limits']['total']['free_after_forecast'],
            Decimal('10500.00'),
        )
        self.assertTrue(all(cb['limit']['has_limit'] for cb in exp_ctx['card_breakdown']))

        # Render all 4 pages (unified + owner filters) and check values & zero purple
        self.client.force_login(self.user)
        pages = [
            (reverse('planner:month'), {'mes': '2027-01'}),
            (reverse('planner:projection'), {'mes': '2027-01'}),
            (reverse('planner:cards'), {'mes': '2027-01'}),
            (reverse('planner:card_expenses'), {'mes': '2027-01'}),
        ]
        for url, params in pages:
            resp = self.client.get(url, params)
            self.assertEqual(resp.status_code, 200, url)
            html = resp.content.decode('utf-8')
            self.assertIn('10.500,00', html, url)  # Geral (Casal) free
            self.assertIn('7.700,00', html, url)   # Eu free
            self.assertIn('2.800,00', html, url)   # Esposa free
            self.assertIn('4.200,00', html, url)   # Inter Gold free
            self.assertNotIn('Cartão Externo Isolado', html, url)
            self.assertNotIn('99.999,00', html, url)
            for forbidden in ('#7c3aed', '#8b5cf6', '#a855f7', '#6d28d9', 'purple', 'violet'):
                self.assertNotIn(forbidden, html.lower(), f'{url} had {forbidden}')

        # Faturas tiles show "Livre R$" and respect owner=spouse filter
        spouse_html = self.client.get(
            reverse('planner:card_expenses'), {'mes': '2027-01', 'owner': 'spouse'}
        ).content.decode('utf-8')
        self.assertIn('Livre R$ 2.800,00', spouse_html)
        self.assertNotIn('Cartão Externo Isolado', spouse_html)
        self.assertNotIn('Inter Gold', spouse_html.split('lm-card-list')[1].split('</div>')[0])

        # Cards page owner=self filter narrows limits_display_cards
        self_cards_ctx = build_cards_and_debts(
            household=self.household, month=target, owner_param='self'
        )
        self.assertEqual(len(self_cards_ctx['limits_display_cards']), 2)
        self.assertTrue(
            all(c['owner_param'] == 'self' for c in self_cards_ctx['limits_display_cards'])
        )

    def test_smart_categorization_rules_manual_override_and_sync_preservation(self):
        from openfinance.card_sync import _sync_card_statement_charges
        from planner.categorization import extract_merchant_pattern

        cases = [
            (
                'anthropic claude sub san francisco ca',
                'Transfers',
                'Trabalho, IA e Tech',
            ),
            ('MERCADOLIVRE*MERC', 'Investments', 'Compras Online'),
            ('Shopee *Andradesportjn 6/6', 'Online shopping', 'Compras Online'),
            ('ALLPFITACADEMIAVILAVELVILA VELHABRA', 'Wellness and fitness', 'Academia e Bem-estar'),
            ('PIX CRED PARC LUCIA HELENA DA SILV', 'Automotive', 'Pix e Transferências'),
            ('Supermercado Perim 2/2', 'Groceries', 'Mercado'),
            ('caldo e pastelaria vel cariacica bra', 'Transportation', 'Restaurantes e Delivery'),
            ('Pet Gloria', 'Pet supplies and vet', 'Pet'),
            ('IOF de compra internacional', 'Tax on financial operations', 'Juros, IOF e Taxas'),
            ('HUBLA *PYCODEBR 10/10', 'School', 'Educação'),
        ]
        for desc, raw_cat, expected in cases:
            got_cat, got_src = resolve_charge_category(desc, raw_category=raw_cat)
            self.assertEqual(got_cat, expected, f'{desc} ({raw_cat})')
            self.assertEqual(got_src, 'auto')
            self.assertIn(got_cat, CANONICAL_CATEGORIES)

        self.assertEqual(
            extract_merchant_pattern('pet gloria             vila velha    bra'),
            'pet gloria',
        )

        # Manual override + rule learning across siblings (isolated per household)
        c1 = CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='cat-sync-1',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 10),
            description='LOJA MYSTERIOSA VILA VELHA BRA',
            category='Outros',
            raw_category='Services',
            amount=Decimal('89.90'),
        )
        c2 = CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='cat-sync-2',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 12),
            description='Loja Mysteriosa 2/3',
            category='Outros',
            raw_category='Services',
            amount=Decimal('89.90'),
        )
        other_user = User.objects.create_user(
            email='outro-cat@example.com', password='strong-password-123'
        )
        other_household = ensure_household_for_user(other_user)
        other_owner = FinancialOwner.objects.get(
            household=other_household, type=FinancialOwner.SELF
        )
        other_card = MonthlyPlanItem.objects.create(
            household=other_household,
            created_by=other_user,
            financial_owner=other_owner,
            name='Cartão Outro Lar Cat',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            start_month=date(2026, 12, 1),
        )
        other_charge = CardStatementCharge.objects.create(
            household=other_household,
            item=other_card,
            external_id='cat-other-1',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 12),
            description='Loja Mysteriosa',
            category='Outros',
            amount=Decimal('50.00'),
        )

        self.client.force_login(self.user)
        resp = self.client.post(
            reverse('planner:card_charge_category', kwargs={'charge_id': c1.pk}),
            {
                'category': 'Casa e Utilidades',
                'apply_to_merchant': '1',
                'mes': '2027-01',
                'owner': 'all',
            },
        )
        self.assertEqual(resp.status_code, 302)
        c1.refresh_from_db()
        c2.refresh_from_db()
        other_charge.refresh_from_db()
        self.assertEqual(c1.category, 'Casa e Utilidades')
        self.assertEqual(c1.category_source, CardStatementCharge.CATEGORY_SOURCE_MANUAL)
        self.assertEqual(c2.category, 'Casa e Utilidades')
        self.assertEqual(c2.category_source, CardStatementCharge.CATEGORY_SOURCE_RULE)
        self.assertEqual(other_charge.category, 'Outros')  # household isolation
        self.assertTrue(
            CardCategoryRule.objects.filter(
                household=self.household,
                match_pattern='loja mysteriosa',
                category='Casa e Utilidades',
                source=CardCategoryRule.SOURCE_MANUAL,
            ).exists()
        )

        # Re-syncing from Pluggy MUST preserve manual override and learned rule
        _sync_card_statement_charges(
            household=self.household,
            plan_item=self.card,
            txs=[
                {
                    'id': 'cat-sync-1',
                    'date': '2026-12-10T00:00:00.000Z',
                    'description': 'LOJA MYSTERIOSA VILA VELHA BRA',
                    'category': 'Investments',
                    'amount': 89.90,
                    'creditCardMetadata': {'billForecastDate': '2027-01'},
                },
                {
                    'id': 'cat-sync-3',
                    'date': '2026-12-18T00:00:00.000Z',
                    'description': 'LOJA MYSTERIOSA FILIAL',
                    'category': 'Services',
                    'amount': 120.00,
                    'creditCardMetadata': {'billForecastDate': '2027-01'},
                },
            ],
            bills=[],
            payment_amounts=set(),
            latest_bill_month=date(2027, 1, 1),
            latest_bill_id=None,
            open_cycle_month=date(2027, 1, 1),
            min_bill_month=date(2026, 12, 1),
        )
        c1.refresh_from_db()
        c3 = CardStatementCharge.objects.get(
            household=self.household, external_id='cat-sync-3'
        )
        self.assertEqual(c1.category, 'Casa e Utilidades')
        self.assertEqual(c1.category_source, CardStatementCharge.CATEGORY_SOURCE_MANUAL)
        self.assertEqual(c1.raw_category, 'Investments')
        self.assertEqual(c3.category, 'Casa e Utilidades')
        self.assertEqual(c3.category_source, CardStatementCharge.CATEGORY_SOURCE_RULE)

        # Smart categorize endpoint with mocked Gemini ignores invalid categories
        unknown = CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='cat-unknown-ai',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 20),
            description='ZXYW COISA ESPECIAL LTDA',
            category='Outros',
            raw_category='Services',
            amount=Decimal('190.00'),
        )
        invalid_unknown = CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='cat-unknown-bad',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2026, 12, 21),
            description='ABCDE COISA ALEATORIA',
            category='Outros',
            raw_category='Services',
            amount=Decimal('40.00'),
        )
        with (
            mock.patch.dict('os.environ', {'GEMINI_API_KEY': 'fake-key'}),
            mock.patch(
                'planner.categorization._call_gemini_json',
                return_value={
                    'zxyw coisa especial ltda': 'Pet',
                    'abcde coisa aleatoria': 'Categoria Invalida XYZ',
                },
            ),
        ):
            ai_resp = self.client.post(
                reverse('planner:card_charges_smart_categorize'),
                {'mes': '2027-01', 'owner': 'all'},
            )
        self.assertEqual(ai_resp.status_code, 302)
        unknown.refresh_from_db()
        invalid_unknown.refresh_from_db()
        c1.refresh_from_db()
        self.assertEqual(unknown.category, 'Pet')
        self.assertEqual(unknown.category_source, CardStatementCharge.CATEGORY_SOURCE_AI)
        self.assertEqual(invalid_unknown.category, 'Outros')
        self.assertEqual(c1.category, 'Casa e Utilidades')  # manual preserved

        # Works cleanly without GEMINI_API_KEY
        with mock.patch.dict('os.environ', {'GEMINI_API_KEY': ''}):
            no_ai_resp = self.client.post(
                reverse('planner:card_charges_smart_categorize'),
                {'mes': '2027-01', 'owner': 'all'},
            )
        self.assertEqual(no_ai_resp.status_code, 302)

        # Page renders Organizar button and drawer category form with zero purple
        page_html = self.client.get(
            reverse('planner:card_expenses'), {'mes': '2027-01'}
        ).content.decode('utf-8')
        self.assertIn('fx-drw-cat-form', page_html)
        self.assertIn('fx-org-btn', page_html)
        self.assertIn('Casa e Utilidades', page_html)
        for forbidden in ('#7c3aed', '#8b5cf6', '#a855f7', '#6d28d9', 'purple', 'violet'):
            self.assertNotIn(forbidden, page_html.lower())


class CategoriesHubTest(TestCase):
    month = date(2026, 12, 1)

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(email='hub@example.com')
        cls.household = ensure_household_for_user(cls.user)
        other_user = User.objects.create_user(email='outro-hub@example.com')
        cls.other = ensure_household_for_user(other_user)

        def card(household, user, owner, name):
            return MonthlyPlanItem.objects.create(
                household=household,
                created_by=user,
                financial_owner=FinancialOwner.objects.get(
                    household=household, type=owner
                ),
                name=name,
                direction=MonthlyPlanItem.EXPENSE,
                debt_type=MonthlyPlanItem.CARD,
                default_amount=Decimal('0.00'),
                start_month=date(2026, 1, 1),
            )

        cls.card = card(cls.household, cls.user, 'self', 'Cartão Inter')
        cls.spouse = card(cls.household, cls.user, 'spouse', 'Cartão Nubank')
        cls.foreign = card(cls.other, other_user, 'self', 'Cartão externo')

    def setUp(self):
        self.client.force_login(self.user)

    def charge(self, description, amount='10.00', *, card=None, month=None, **kwargs):
        card = card or self.card
        return CardStatementCharge.objects.create(
            household=card.household,
            item=card,
            external_id=str(CardStatementCharge.objects.count() + 1),
            bill_month=month or self.month,
            transaction_date=month or self.month,
            description=description,
            amount=Decimal(amount),
            **kwargs,
        )

    def test_taxonomy_merchants_and_pluggy(self):
        self.assertEqual(
            CANONICAL_CATEGORIES,
            (
                'Mercado',
                'Casa e Utilidades',
                'Saúde e Farmácia',
                'Transporte e Carro',
                'Assinaturas e Telecom',
                'Restaurantes e Delivery',
                'Vestuário e Beleza',
                'Academia e Bem-estar',
                'Pet',
                'Lazer e Viagem',
                'Trabalho, IA e Tech',
                'Educação',
                'Compras Online',
                'Juros, IOF e Taxas',
                'Pix e Transferências',
                'Outros',
            ),
        )
        examples = {
            'Trabalho, IA e Tech': [
                'stripe-z.ai',
                'KaBuM!',
                'Anomaly',
                'Google Ads',
                'Cursor',
            ],
            'Assinaturas e Telecom': [
                'Vivo Easy',
                'Claro TV',
                'iFood Club',
                'Amazon Prime',
            ],
            'Casa e Utilidades': ['Dufrio', 'HD Home', 'Arlindo Broedel', 'Multcópias'],
            'Vestuário e Beleza': ['Zp*Usefe', 'Studio 08', 'O Boticário'],
            'Restaurantes e Delivery': ['fernandolanch', 'Sky Lanches', 'UberEats'],
            'Mercado': ['hunger comercio', 'Província do Pão', 'Distribuidorado'],
            'Compras Online': ['Mercado Livre', 'MercadoLivre*loja'],
            'Lazer e Viagem': ['Eventim'],
        }
        for expected, merchants in examples.items():
            for merchant in merchants:
                with self.subTest(merchant=merchant):
                    self.assertEqual(
                        resolve_charge_category(merchant, 'Transfers'),
                        (expected, 'auto'),
                    )
        for expected, labels in {
            'Trabalho, IA e Tech': ['Digital services', 'Electronics', 'Software'],
            'Assinaturas e Telecom': [
                'Telecommunications',
                'Subscriptions',
                'Internet',
            ],
            'Vestuário e Beleza': [
                'Clothing',
                'Apparel',
                'Sports goods',
                'Beauty',
                'Personal care',
            ],
        }.items():
            for label in labels:
                with self.subTest(label=label):
                    self.assertEqual(
                        resolve_charge_category('XYZ', label), (expected, 'auto')
                    )

    def test_hub_history_month_totals_owners_suggestions_and_rule_counts(self):
        old = self.charge('MP*Loja Azul 1/2', '-0.11', month=date(2026, 10, 1))
        new = self.charge(
            'Loja Azul Vitória',
            '30.12',
            card=self.spouse,
            category='Outros',
            raw_category='Services',
        )
        self.charge('Outra Loja', '1.99')
        self.charge('Compra A', '10.01', category='Pet')
        self.charge('Compra B', '9.99', category='Pet')
        self.charge('Compra C', '-7.90', category='Mercado')
        self.charge('Loja Azul', '999.00', card=self.foreign)
        CardCategoryRule.objects.create(
            household=self.household, match_pattern='loja azul', category='Pet'
        )
        CardCategoryRule.objects.create(
            household=self.other, match_pattern='loja azul', category='Mercado'
        )

        url = reverse('planner:categories_hub')
        self.assertEqual(url, '/plano/categorias/')
        response = self.client.get(url, {'mes': '2026-12', 'aba': 'overview'})
        self.assertEqual(response.status_code, 200)
        ctx = response.context
        self.assertEqual(ctx['active_tab'], 'categories')
        self.assertEqual(ctx['active_hub_tab'], 'overview')
        self.assertEqual(ctx['month_key'], '2026-12')
        self.assertEqual(ctx['month_label'], 'Dezembro de 2026')
        self.assertTrue(
            any(p['is_current'] and p['key'] == '2026-12' for p in ctx['month_pills'])
        )
        self.assertEqual(ctx['canonical_categories_selectable'], CANONICAL_CATEGORIES)
        self.assertEqual(ctx['pending_categories_count'], 3)
        self.assertEqual(ctx['pending_groups_count'], 2)
        self.assertEqual(ctx['pending_charges_count'], 3)
        self.assertEqual(ctx['pending_total'], Decimal('32.00'))
        self.assertEqual(ctx['total_charges_count'], 6)
        self.assertEqual(ctx['categorized_charges_count'], 3)
        self.assertEqual(ctx['categorized_pct'], 50)
        group = ctx['pending_groups'][0]
        self.assertEqual(group['pattern'], 'loja azul')
        self.assertEqual(group['sample_description'], new.description)
        self.assertEqual(group['raw_category'], 'Services')
        self.assertEqual(group['latest_date'], self.month)
        self.assertEqual(group['charge_ids'], [new.pk, old.pk])
        self.assertEqual(group['charges_count'], 2)
        self.assertEqual(group['total_amount'], Decimal('30.01'))
        self.assertEqual(group['card_abbr'], 'NU')
        self.assertEqual(group['cards_summary'], 'Nubank · Inter')
        self.assertEqual(
            group['owner_badges'],
            [
                {'type': 'spouse', 'label': 'Esposa'},
                {'type': 'self', 'label': 'Eu'},
            ],
        )
        suggestions = group['suggested_categories']
        self.assertEqual(suggestions[0], 'Pet')
        self.assertTrue(4 <= len(set(suggestions)) <= 6)
        self.assertLessEqual(set(suggestions), set(CANONICAL_CATEGORIES) - {'Outros'})
        self.assertEqual(ctx['month_categorized_total'], Decimal('52.11'))
        self.assertEqual(
            ctx['category_cards'],
            [
                {
                    'name': 'Outros',
                    'total': Decimal('32.11'),
                    'count': 2,
                    'pct': 62,
                    'bar_pct': 100,
                    'tone_class': 'cat-tone-other',
                },
                {
                    'name': 'Pet',
                    'total': Decimal('20.00'),
                    'count': 2,
                    'pct': 38,
                    'bar_pct': 62,
                    'tone_class': 'cat-tone-1',
                },
            ],
        )
        for owner, pending, monthly in [
            ('self', '1.88', '21.99'),
            ('spouse', '30.12', '30.12'),
        ]:
            with self.assertNumQueries(2):
                data = build_categories_hub(
                    household=self.household,
                    month=self.month,
                    owner_param=owner,
                    tab='rules',
                )
            self.assertEqual(data['owner_filter'], owner)
            self.assertEqual(data['active_hub_tab'], 'rules')
            self.assertEqual(data['pending_total'], Decimal(pending))
            self.assertEqual(data['month_categorized_total'], Decimal(monthly))
            self.assertEqual(len(data['rules']), 1)
            self.assertEqual(data['rules'][0].matched_count, 2)

    def test_empty_and_invalid_filters(self):
        self.charge('Externo', card=self.foreign)
        data = build_categories_hub(
            household=self.household, month=self.month, owner_param='xyz', tab='xyz'
        )
        self.assertEqual(data['owner_filter'], 'all')
        self.assertEqual(data['active_hub_tab'], 'pending')
        self.assertEqual(data['categorized_pct'], 100)
        self.assertEqual(data['total_charges_count'], 0)
        self.assertEqual(data['pending_groups'], [])
        self.assertEqual(data['category_cards'], [])
        self.assertIsInstance(data['pending_total'], Decimal)
        self.assertIsInstance(data['month_categorized_total'], Decimal)

    def test_triage_json_learns_from_charge_and_updates_siblings_only_in_household(
        self,
    ):
        first = self.charge('MP*Loja Azul', category='Outros', raw_category='Services')
        second = self.charge('Loja Azul 2/4')
        sibling = self.charge('Loja Azul Vitória', card=self.spouse)
        manual = self.charge('Loja Azul', category='Educação', category_source='manual')
        foreign = self.charge('Loja Azul', card=self.foreign)
        self.charge('Outra Loja', '1234.56')
        self.charge('Pendente esposa', '2.00', card=self.spouse)
        response = self.client.post(
            reverse('planner:card_merchant_triage'),
            {
                'charge_ids': f'{first.pk},{second.pk},{second.pk}',
                'pattern': 'loja azul',
                'category': 'Pet',
                'owner': 'self',
            },
            HTTP_ACCEPT='text/html, application/json',
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data.pop('message'))
        self.assertEqual(
            data,
            {
                'status': 'ok',
                'pattern': 'loja azul',
                'category': 'Pet',
                'rule_saved': True,
                'updated_count': 3,
                'pending_groups_count': 1,
                'pending_charges_count': 1,
                'pending_total_fmt': '1.234,56',
                'categorized_charges_count': 3,
                'categorized_pct': 75,
                'total_charges_count': 4,
                'rules_count': 1,
            },
        )
        for charge, category, source in [
            (first, 'Pet', 'manual'),
            (second, 'Pet', 'rule'),
            (sibling, 'Pet', 'rule'),
            (manual, 'Educação', 'manual'),
            (foreign, '', 'auto'),
        ]:
            charge.refresh_from_db()
            self.assertEqual(
                (charge.category, charge.category_source), (category, source)
            )
        self.assertEqual(first.raw_category, 'Services')
        rule = CardCategoryRule.objects.get()
        self.assertEqual(
            (rule.household, rule.match_pattern), (self.household, 'loja azul')
        )

    def test_triage_form_without_learning_preserves_navigation(self):
        first, second, sibling = [self.charge('Loja Azul') for _ in range(3)]
        response = self.client.post(
            reverse('planner:card_merchant_triage'),
            {
                'charge_ids': [first.pk, second.pk],
                'category': 'Mercado',
                'apply_to_merchant': '0',
                'mes': '2026-12',
                'owner': 'self',
                'aba': 'pending',
            },
        )
        self.assertRedirects(
            response, '/plano/categorias/?mes=2026-12&owner=self&aba=pending'
        )
        self.assertEqual(
            CardStatementCharge.objects.filter(
                category='Mercado', category_source='manual'
            ).count(),
            2,
        )
        sibling.refresh_from_db()
        self.assertEqual(sibling.category, '')
        self.assertFalse(CardCategoryRule.objects.exists())

    def test_bulk_patterns_json_form_and_multiple_ids(self):
        first = self.charge('Loja Um')
        second = self.charge('MP*Loja Dois', category='Outros')
        third = self.charge('Loja Três')
        foreign = self.charge('Loja Um', card=self.foreign)
        url = reverse('planner:card_bulk_categorize')
        response = self.client.post(
            url,
            {
                'patterns': ['loja um', 'loja dois'],
                'category': 'Pet',
            },
            content_type='application/json',
        )
        self.assertEqual(response.json()['updated_count'], 2)
        self.assertEqual(response.json()['rules_count'], 2)
        self.assertEqual(response.json()['pending_charges_count'], 1)
        response = self.client.post(
            url,
            {
                'patterns': '["loja tres"]',
                'category': 'Mercado',
                'apply_to_merchant': '0',
            },
        )
        self.assertRedirects(response, '/plano/categorias/')
        third.refresh_from_db()
        self.assertEqual(third.category, 'Mercado')
        response = self.client.post(
            url,
            {
                'charge_ids': [first.pk, second.pk],
                'category': 'Educação',
                'apply_to_merchant': '0',
            },
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(response.json()['categorized_pct'], 100)
        self.assertEqual(response.json()['updated_count'], 2)
        self.assertEqual(
            CardStatementCharge.objects.filter(category='Educação').count(), 2
        )
        foreign.refresh_from_db()
        self.assertEqual(foreign.category, '')
        self.assertFalse(CardCategoryRule.objects.filter(household=self.other).exists())

    def test_review_fixes_dl_google_stale_triage_and_specific_rule_precedence(self):
        from planner.categorization import (
            recategorize_household_charges,
            resolve_charge_category,
        )

        # 1. DL GOOGLE stays classified (Assinaturas e Telecom), not Outros
        dl_cat, _ = resolve_charge_category('DL GOOGLE*Google One', raw_category='Services')
        self.assertEqual(dl_cat, 'Assinaturas e Telecom')

        # 2. Stale triage tab refuses (409) to overwrite a manual non-pending edit
        stale = self.charge('Loja Stale', category='Outros')
        stale.category = 'Casa e Utilidades'
        stale.category_source = CardStatementCharge.CATEGORY_SOURCE_MANUAL
        stale.save(update_fields=['category', 'category_source'])
        resp = self.client.post(
            reverse('planner:card_merchant_triage'),
            {
                'charge_ids': [stale.pk],
                'pattern': 'loja stale',
                'category': 'Pet',
            },
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 409)
        stale.refresh_from_db()
        self.assertEqual(stale.category, 'Casa e Utilidades')

        # 3. Editing a broad rule does not clobber a more specific rule
        broad_rule = CardCategoryRule.objects.create(
            household=self.household,
            match_pattern='loja azul',
            category='Outros',
            source=CardCategoryRule.SOURCE_MANUAL,
        )
        CardCategoryRule.objects.create(
            household=self.household,
            match_pattern='loja azul centro',
            category='Pet',
            source=CardCategoryRule.SOURCE_MANUAL,
        )
        ch_broad = self.charge('Loja Azul Norte', category='Outros')
        ch_spec = self.charge('Loja Azul Centro', category='Pet')
        self.client.post(
            reverse('planner:card_category_rule_update', kwargs={'rule_id': broad_rule.pk}),
            {'category': 'Mercado'},
        )
        ch_broad.refresh_from_db()
        ch_spec.refresh_from_db()
        self.assertEqual(ch_broad.category, 'Mercado')
        self.assertEqual(ch_spec.category, 'Pet')

        # 4. Concurrent manual edit made during Gemini HTTP wait is preserved
        race_ch = self.charge('Loja Race Unica', category='Outros', raw_category='Services')

        def race_gemini(merchants):
            CardStatementCharge.objects.filter(pk=race_ch.pk).update(
                category='Educação',
                category_source=CardStatementCharge.CATEGORY_SOURCE_MANUAL,
            )
            return {'loja race unica': 'Casa e Utilidades'}

        with (
            mock.patch.dict('os.environ', {'GEMINI_API_KEY': 'fake-key'}),
            mock.patch('planner.categorization.classify_merchants_with_gemini', side_effect=race_gemini),
        ):
            recategorize_household_charges(household=self.household, user=self.user, use_ai=True)
        race_ch.refresh_from_db()
        self.assertEqual(race_ch.category, 'Educação')
        self.assertEqual(race_ch.category_source, CardStatementCharge.CATEGORY_SOURCE_MANUAL)

    def test_invalid_and_cross_household_selections_do_not_write(self):
        own = self.charge('Loja Azul')
        foreign = self.charge('Loja Azul', card=self.foreign)
        for endpoint in ('card_bulk_categorize', 'card_merchant_triage'):
            url = reverse(f'planner:{endpoint}')
            for ids, category, status in [
                ([own.pk], '  ', 400),
                (['abc'], 'Pet', 400),
                ([], 'Pet', 400),
                ([foreign.pk], 'Pet', 404),
                ([own.pk, foreign.pk], 'Pet', 404),
            ]:
                response = self.client.post(
                    url,
                    {
                        'charge_ids': ids,
                        'category': category,
                    },
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json()['status'], 'error')
        self.assertFalse(CardCategoryRule.objects.exists())
        self.assertFalse(CardStatementCharge.objects.exclude(category='').exists())

    def test_bulk_without_learning_limits_selected_patterns_to_owner(self):
        own = self.charge('Loja Um')
        spouse = self.charge('Loja Um', card=self.spouse)
        response = self.client.post(
            reverse('planner:card_bulk_categorize'),
            {
                'owner': 'self',
                'patterns': ['loja um'],
                'apply_to_merchant': False,
                'category': 'Pet',
            },
            content_type='application/json',
        )
        self.assertEqual(response.json()['updated_count'], 1)
        self.assertEqual(response.json()['pending_charges_count'], 0)
        self.assertFalse(response.json()['rule_saved'])
        own.refresh_from_db()
        spouse.refresh_from_db()
        self.assertEqual((own.category, spouse.category), ('Pet', ''))

    def test_stale_triage_pattern_cannot_create_a_rule(self):
        own = self.charge('Loja Um')
        response = self.client.post(
            reverse('planner:card_merchant_triage'),
            {
                'charge_ids': own.pk,
                'pattern': 'loja dois',
                'category': 'Pet',
            },
            HTTP_ACCEPT='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(CardCategoryRule.objects.exists())
        own.refresh_from_db()
        self.assertEqual(own.category, '')

    def test_login_and_post_required(self):
        self.client.logout()
        self.assertEqual(
            self.client.get(reverse('planner:categories_hub')).status_code, 302
        )
        self.client.force_login(self.user)
        for url in (
            reverse('planner:card_merchant_triage'),
            reverse('planner:card_bulk_categorize'),
            reverse('planner:card_category_rule_update', args=[1]),
            reverse('planner:card_category_rule_delete', args=[1]),
        ):
            self.assertEqual(self.client.get(url).status_code, 405)

    def test_bulk_rolls_back_if_rule_creation_fails(self):
        first, second = self.charge('Loja A'), self.charge('Loja B')
        with mock.patch.object(
            CardCategoryRule.objects,
            'update_or_create',
            side_effect=RuntimeError('falha simulada'),
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    reverse('planner:card_bulk_categorize'),
                    {
                        'charge_ids': [first.pk, second.pk],
                        'category': 'Pet',
                    },
                )
        self.assertFalse(CardStatementCharge.objects.exclude(category='').exists())

    def test_edit_and_delete_rules_preserve_overrides_and_other_households(self):
        own = self.charge('MP*Loja São João 2/3', category='Outros')
        manual = self.charge('Loja São João', category='Pet', category_source='manual')
        foreign = self.charge('Loja São João', card=self.foreign)
        rule, other = [
            CardCategoryRule.objects.create(
                household=household,
                match_pattern='loja sao joao',
                category='Pet',
                source='ai',
            )
            for household in (self.household, self.other)
        ]
        for action in ('update', 'delete'):
            endpoint = f'planner:card_category_rule_{action}'
            response = self.client.post(
                reverse(endpoint, args=[other.pk]), {'category': 'Mercado'}
            )
            self.assertEqual(response.status_code, 404)
            response = self.client.post(
                reverse(endpoint, args=[rule.pk]), {'category': 'Mercado'}
            )
            self.assertRedirects(response, '/plano/categorias/?aba=rules')
            if action == 'update':
                rule.refresh_from_db()
                self.assertEqual((rule.category, rule.source), ('Mercado', 'manual'))
        self.assertFalse(CardCategoryRule.objects.filter(pk=rule.pk).exists())
        other.refresh_from_db()
        self.assertEqual((other.category, other.source), ('Pet', 'ai'))
        for charge, category, source in [
            (own, 'Mercado', 'rule'),
            (manual, 'Pet', 'manual'),
            (foreign, '', 'auto'),
        ]:
            charge.refresh_from_db()
            self.assertEqual(
                (charge.category, charge.category_source), (category, source)
            )

    @mock.patch.dict('os.environ', {'GEMINI_API_KEY': ''})
    def test_smart_categorization_redirect_is_allowlisted(self):
        url = reverse('planner:card_charges_smart_categorize')
        for target, expected in [
            (
                'categories_hub',
                '/plano/categorias/?mes=2026-12&owner=self&aba=overview',
            ),
            ('https://example.org', '/plano/faturas/?mes=2026-12&owner=self'),
            ('', '/plano/faturas/?mes=2026-12&owner=self'),
        ]:
            data = {'mes': '2026-12', 'owner': 'self', 'aba': 'overview'}
            if target:
                data['next'] = target
            self.assertRedirects(self.client.post(url, data), expected)

    def test_migration_batches_rollback_and_manual_override(self):
        migration = import_module('planner.migrations.0011_refine_categories_taxonomy')
        manual = self.charge(
            'KaBuM!', category='Pet', category_source='manual', raw_category='Other'
        )
        legacy = self.charge('Loja sem nome', category='Vestuário e Estilo')
        CardStatementCharge.objects.bulk_create(
            [
                CardStatementCharge(
                    household=self.household,
                    item=self.card,
                    external_id=f'migrate-{i}',
                    bill_month=self.month,
                    transaction_date=self.month,
                    amount=Decimal('0.01'),
                    description='KaBuM!',
                    raw_category='Electronics',
                    category='Compras Online',
                )
                for i in range(501)
            ]
        )
        self.charge('Loja Coral', category='Pet', category_source='rule')
        self.charge(
            'Loja Coral', card=self.foreign, category='Mercado', category_source='rule'
        )
        for household, category in [(self.household, 'Pet'), (self.other, 'Mercado')]:
            CardCategoryRule.objects.create(
                household=household, match_pattern='loja coral', category=category
            )
        editor = connection.schema_editor()
        for operation, expected, clothing in [
            (
                migration.recategorize_forward,
                'Trabalho, IA e Tech',
                'Vestuário e Beleza',
            ),
            (migration.recategorize_backward, 'Compras Online', 'Vestuário e Estilo'),
        ]:
            operation(apps, editor)
            manual.refresh_from_db()
            legacy.refresh_from_db()
            self.assertEqual(
                (manual.category, manual.raw_category, manual.category_source),
                ('Pet', 'Other', 'manual'),
            )
            self.assertEqual(legacy.category, clothing)
            for household, category in [
                (self.household, 'Pet'),
                (self.other, 'Mercado'),
            ]:
                self.assertEqual(
                    CardStatementCharge.objects.get(
                        household=household, description='Loja Coral'
                    ).category,
                    category,
                )
                self.assertEqual(
                    CardCategoryRule.objects.get(household=household).category, category
                )
            self.assertEqual(
                CardStatementCharge.objects.filter(
                    category=expected,
                    raw_category='Electronics',
                    category_source='auto',
                ).count(),
                501,
            )


class AnnualCycleCutoffTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='ciclo@example.com', password='strong-password-123'
        )
        self.household = ensure_household_for_user(self.user)
        self.household.planning_start_month = date(2027, 1, 1)
        self.household.save(update_fields=['planning_start_month'])
        self.owner_self = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        self.owner_shared = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SHARED
        )

        # Other household must stay isolated
        self.other_user = User.objects.create_user(
            email='other-ciclo@example.com', password='strong-password-123'
        )
        self.other_household = ensure_household_for_user(self.other_user)
        self.other_household.planning_start_month = None
        self.other_household.save(update_fields=['planning_start_month'])

        # Historical income/expense in Dec/2026 (+5000.00 surplus MUST NOT leak into 2027!)
        MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_self,
            name='Salário 2026',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.INCOME_FIXED,
            due_day=5,
            default_amount=Decimal('6000.00'),
            start_month=date(2026, 12, 1),
            end_month=date(2026, 12, 1),
        )
        MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_shared,
            name='Conta Dez',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.FIXED,
            due_day=10,
            default_amount=Decimal('1000.00'),
            start_month=date(2026, 12, 1),
            end_month=date(2026, 12, 1),
        )

        # Active 2027 cycle: Jan=-500.00, Feb=+1000.00 (YTD +500.00), Mar=+1000.00 (YTD +1500.00)
        MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_self,
            name='Salário 2027',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.INCOME_FIXED,
            due_day=5,
            default_amount=Decimal('2000.00'),
            start_month=date(2027, 1, 1),
        )
        MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_shared,
            name='Aluguel',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.FIXED,
            due_day=10,
            default_amount=Decimal('1000.00'),
            start_month=date(2027, 1, 1),
        )
        MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_shared,
            name='Extra Jan',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.FIXED,
            due_day=12,
            default_amount=Decimal('1500.00'),
            start_month=date(2027, 1, 1),
            end_month=date(2027, 1, 1),
        )

        # Card with one pending charge in 2026-12 and one in 2027-01
        self.card = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_self,
            name='Cartão Teste',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=10,
            default_amount=Decimal('0.00'),
            start_month=date(2026, 12, 1),
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='hist-2026-12',
            bill_month=date(2026, 12, 1),
            transaction_date=date(2026, 12, 10),
            amount=Decimal('50.00'),
            description='LOJA HISTORICA 2026',
            category='Outros',
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='active-2027-01',
            bill_month=date(2027, 1, 1),
            transaction_date=date(2027, 1, 5),
            amount=Decimal('75.00'),
            description='LOJA ATIVA 2027',
            category='Outros',
        )

    def test_default_month_and_historical_isolation_web(self):
        from unittest import mock

        from planner.services import build_projection_matrix

        self.client.force_login(self.user)
        with mock.patch('django.utils.timezone.localdate', return_value=date(2026, 12, 25)):
            # Default /plano/ jumps to Jan/2027 and does NOT leak Dec/2026 +5000 surplus
            res = self.client.get(reverse('planner:month'))
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.context['month_key'], '2027-01')
            self.assertFalse(res.context['is_historical'])
            self.assertEqual(res.context['ytd_balance'], Decimal('-500.00'))
            self.assertEqual(res.context['pending_categories_count'], 1)
            html = res.content.decode('utf-8')
            self.assertIn('Acumulado Jan/27', html)
            self.assertIn('?mes=2026-12', html)

            # Historical Dec/2026 remains fully visible with calm banner and ytd_balance=None
            hist = self.client.get(reverse('planner:month') + '?mes=2026-12')
            self.assertEqual(hist.status_code, 200)
            self.assertTrue(hist.context['is_historical'])
            self.assertIsNone(hist.context['ytd_balance'])
            hist_html = hist.content.decode('utf-8')
            self.assertIn('Histórico', hist_html)
            self.assertIn('Salário 2026', hist_html)

            # Projection starting at Jan/2027 accumulates -500 -> +500 -> +1500
            proj = build_projection_matrix(
                household=self.household,
                start_month=date(2027, 1, 1),
                months_count=3,
            )
            self.assertEqual(
                proj['totals_running_balance'],
                [Decimal('-500.00'), Decimal('500.00'), Decimal('1500.00')],
            )

            # Mid-year projection starting at Mar/2027 still includes Jan+Feb of 2027
            proj_mid = build_projection_matrix(
                household=self.household,
                start_month=date(2027, 3, 1),
                months_count=2,
            )
            self.assertEqual(
                proj_mid['totals_running_balance'],
                [Decimal('1500.00'), Decimal('2500.00')],
            )

    def test_categories_cutoff_toggle_and_cycle_settings_isolation(self):
        self.client.force_login(self.user)

        # Default excludes Dec/2026 pending charge
        hub_default = self.client.get(reverse('planner:categories_hub'))
        self.assertEqual(hub_default.status_code, 200)
        self.assertEqual(hub_default.context['pending_charges_count'], 1)
        self.assertIn('LOJA ATIVA 2027', hub_default.content.decode('utf-8'))
        self.assertNotIn('LOJA HISTORICA 2026', hub_default.content.decode('utf-8'))

        # ?historico=1 includes both
        hub_hist = self.client.get(reverse('planner:categories_hub') + '?historico=1')
        self.assertEqual(hub_hist.status_code, 200)
        self.assertEqual(hub_hist.context['pending_charges_count'], 2)
        self.assertIn('LOJA HISTORICA 2026', hub_hist.content.decode('utf-8'))

        # Updating cycle start affects ONLY current household
        post_res = self.client.post(
            reverse('planner:cycle_settings'),
            {'planning_start_month': '2027-02'},
        )
        self.assertEqual(post_res.status_code, 302)
        self.household.refresh_from_db()
        self.other_household.refresh_from_db()
        self.assertEqual(self.household.planning_start_month, date(2027, 2, 1))
        self.assertIsNone(self.other_household.planning_start_month)

    def test_api_default_month_and_ytd_fields(self):
        import os
        from unittest import mock

        with (
            mock.patch.dict(
                os.environ,
                {
                    'LAR_FINANCE_API_TOKEN': 'cycle-secret-token',
                    'LAR_FINANCE_HOUSEHOLD_ID': str(self.household.pk),
                },
            ),
            mock.patch('django.utils.timezone.localdate', return_value=date(2026, 12, 25)),
        ):
            sum_res = self.client.get(
                '/api/planner/summary/',
                HTTP_AUTHORIZATION='Bearer cycle-secret-token',
            )
            self.assertEqual(sum_res.status_code, 200)
            payload = sum_res.json()
            self.assertEqual(payload['month'], '2027-01')
            self.assertFalse(payload['is_historical'])
            self.assertEqual(payload['planning_start_month'], '2027-01')
            self.assertEqual(payload['ytd_balance'], '-500.00')
            self.assertEqual(payload['ytd_span_label'], 'Jan/27')

            proj_res = self.client.get(
                '/api/planner/projection/?mes=2027-01&meses=3',
                HTTP_AUTHORIZATION='Bearer cycle-secret-token',
            )
            self.assertEqual(proj_res.status_code, 200)
            proj_payload = proj_res.json()
            self.assertEqual(
                proj_payload['totals']['running_balance'],
                ['-500.00', '500.00', '1500.00'],
            )

    def test_universal_month_nav_arrows_and_locked_historical_pills(self):
        from unittest import mock

        self.client.force_login(self.user)
        routes = [
            ('planner:month', {}),
            ('planner:projection', {'meses': '6'}),
            ('planner:cards', {}),
            ('planner:card_expenses', {'tipo': 'posted', 'q': 'loja'}),
            ('planner:categories_hub', {'aba': 'overview', 'historico': '1'}),
        ]
        with mock.patch('django.utils.timezone.localdate', return_value=date(2026, 12, 25)):
            for route_name, extra in routes:
                res = self.client.get(reverse(route_name), extra)
                self.assertEqual(res.status_code, 200, route_name)
                html = res.content.decode('utf-8')
                self.assertIn('p-month-nav', html, route_name)
                self.assertIn('p-month-arrow', html, route_name)
                self.assertIn('is-historical', html, route_name)
                self.assertIn('mes=2026-12', html, route_name)
                self.assertIn('mes=2027-02', html, route_name)
                self.assertIn('p-month-lock', html, route_name)

                # Verify extra query params are preserved on month navigation links
                if route_name == 'planner:projection':
                    self.assertIn('mes=2026-12&amp;meses=6', html)
                elif route_name == 'planner:card_expenses':
                    self.assertIn('tipo=posted', html)
                    self.assertIn('q=loja', html)
                elif route_name == 'planner:categories_hub':
                    self.assertIn('aba=overview', html)
                    self.assertIn('historico=1', html)

                # Navigating back into 2026 stays navigable with arrows and locked historical pills
                hist_res = self.client.get(
                    reverse(route_name), {**extra, 'mes': '2026-11'}
                )
                self.assertEqual(hist_res.status_code, 200, route_name)
                hist_html = hist_res.content.decode('utf-8')
                self.assertIn('mes=2026-10', hist_html, route_name)
                self.assertIn('mes=2026-12', hist_html, route_name)
                pills = hist_res.context['month_pills']
                by_key = {p['key']: p for p in pills}
                self.assertTrue(by_key['2026-11']['is_historical'])
                self.assertTrue(by_key['2026-11']['is_current'])
                self.assertTrue(by_key['2026-12']['is_historical'])
                self.assertFalse(by_key['2027-01']['is_historical'])


class BankBalancesSummaryAndModalTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='saldos@example.com', password='strong-password-123'
        )
        self.household = ensure_household_for_user(self.user)
        self.owner_self = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SELF
        )
        self.owner_spouse = FinancialOwner.objects.get(
            household=self.household, type=FinancialOwner.SPOUSE
        )
        self.other_user = User.objects.create_user(
            email='other-saldos@example.com', password='strong-password-123'
        )
        self.other_household = ensure_household_for_user(self.other_user)
        self.other_owner = FinancialOwner.objects.get(
            household=self.other_household, type=FinancialOwner.SELF
        )

    def _create_bank_link(self, *, household, user, owner, profile, item_id, acc_id, name, subtype, balance):
        from django.utils import timezone

        from accounts.models import Account
        from openfinance.models import PluggyAccountLink, PluggyItem

        item, _ = PluggyItem.objects.get_or_create(
            household=household,
            item_id=item_id,
            defaults={
                'owner_profile': profile,
                'connector_id': 200,
                'connector_name': 'MeuPluggy',
                'status': 'UPDATED',
            },
        )
        account = Account.objects.create(
            user=user,
            household=household,
            financial_owner=owner,
            name=name,
            type=Account.SAVINGS if subtype == 'SAVINGS_ACCOUNT' else Account.CHECKING,
        )
        return PluggyAccountLink.objects.create(
            household=household,
            item=item,
            pluggy_account_id=acc_id,
            account=account,
            pluggy_type='BANK',
            pluggy_subtype=subtype,
            synced_balance=balance,
            balance_updated_at=timezone.now() if balance is not None else None,
        )

    def test_summary_isolation_exact_decimal_and_zero_surplus_leak(self):
        from planner.services import build_bank_balances_summary

        self._create_bank_link(
            household=self.household,
            user=self.user,
            owner=self.owner_self,
            profile='self',
            item_id='item-self-1',
            acc_id='acc-nu',
            name='Nu Pagamentos S.A. (Conta Pré-paga) — Conta corrente',
            subtype='CHECKING_ACCOUNT',
            balance=Decimal('1000.10'),
        )
        self._create_bank_link(
            household=self.household,
            user=self.user,
            owner=self.owner_self,
            profile='self',
            item_id='item-self-2',
            acc_id='acc-inter-sav',
            name='BANCO INTER — Poupança',
            subtype='SAVINGS_ACCOUNT',
            balance=Decimal('500.25'),
        )
        self._create_bank_link(
            household=self.household,
            user=self.user,
            owner=self.owner_spouse,
            profile='spouse',
            item_id='item-spouse-1',
            acc_id='acc-itau-spouse',
            name='itau — Conta corrente',
            subtype='CHECKING_ACCOUNT',
            balance=Decimal('-50.10'),
        )
        # Other household MUST stay isolated
        self._create_bank_link(
            household=self.other_household,
            user=self.other_user,
            owner=self.other_owner,
            profile='self',
            item_id='item-other',
            acc_id='acc-other',
            name='Caixa — Conta corrente',
            subtype='CHECKING_ACCOUNT',
            balance=Decimal('99999.99'),
        )

        summary = build_bank_balances_summary(household=self.household)
        self.assertEqual(summary['total_balance'], Decimal('1450.25'))
        self.assertEqual(summary['accounts_count'], 3)
        self.assertTrue(summary['has_multiple_owners'])
        self.assertEqual(
            [a['bank_name'] for a in summary['accounts']],
            ['Nubank', 'Inter', 'Itaú'],
        )
        # Surplus in month snapshot must NOT be polluted by cash balance
        snap = build_month_snapshot(household=self.household, month=date(2027, 1, 1))
        self.assertEqual(snap['surplus'], Decimal('0.00'))

        # Modal HTML renders trigger button + values cleanly
        self.client.force_login(self.user)
        res = self.client.get(reverse('planner:month'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')
        self.assertIn('bank-balances-modal', html)
        self.assertIn('p-bal-btn', html)
        self.assertIn('1.450,25', html)
        self.assertNotIn('99.999,99', html)

        # AJAX refresh endpoint updates balances strictly within household
        with mock.patch(
            'planner.views.sync_household_bank_balances',
            return_value={
                'household_id': self.household.pk,
                'items_processed': 3,
                'bank_accounts_synced': 3,
                'errors': [],
            },
        ):
            refresh = self.client.post(reverse('planner:sync_bank_balances'))
        self.assertEqual(refresh.status_code, 200)
        payload = refresh.json()
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['summary']['total_balance'], '1450.25')


