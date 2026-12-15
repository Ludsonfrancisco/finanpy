import copy
import json
import os
import urllib.error
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import include, path

from ai.assistant import run_assistant_turn
from ai.tools import ToolExecutor
from core import urls as core_urls
from households.models import FinancialOwner
from households.services import ensure_household_for_user
from planner.models import (
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
)

User = get_user_model()

urlpatterns = [
    path('ai/', include('ai.urls')),
    *[p for p in core_urls.urlpatterns if getattr(p, 'app_name', None) != 'ai'],
]


class AssistantBaseTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='casal.ai@example.com',
            password='strong-password-123',
        )
        self.household = ensure_household_for_user(self.user)
        self.owner_self = FinancialOwner.objects.get(
            household=self.household,
            type=FinancialOwner.SELF,
        )
        self.owner_shared = FinancialOwner.objects.get(
            household=self.household,
            type=FinancialOwner.SHARED,
        )

        self.other_user = User.objects.create_user(
            email='outro.ai@example.com',
            password='strong-password-123',
        )
        self.other_household = ensure_household_for_user(self.other_user)
        self.other_owner = FinancialOwner.objects.get(
            household=self.other_household,
            type=FinancialOwner.SELF,
        )

        self.salary = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_self,
            name='Salário principal',
            direction=MonthlyPlanItem.INCOME,
            debt_type=MonthlyPlanItem.INCOME_FIXED,
            default_amount=Decimal('8000.00'),
            start_month=date(2026, 1, 1),
        )
        self.internet = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_shared,
            name='Internet fibra',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.FIXED,
            due_day=10,
            default_amount=Decimal('150.00'),
            start_month=date(2026, 1, 1),
        )
        self.card = MonthlyPlanItem.objects.create(
            household=self.household,
            created_by=self.user,
            financial_owner=self.owner_self,
            name='Cartão Nubank',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            due_day=15,
            default_amount=Decimal('0.00'),
            start_month=date(2026, 1, 1),
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=self.card,
            month=date(2026, 1, 1),
            amount=Decimal('1250.50'),
            is_paid=False,
        )
        MonthlyEntry.objects.create(
            household=self.household,
            item=self.internet,
            month=date(2026, 1, 1),
            is_paid=True,
        )

        self.other_item = MonthlyPlanItem.objects.create(
            household=self.other_household,
            created_by=self.other_user,
            financial_owner=self.other_owner,
            name='Conta secreta vizinho',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.FIXED,
            default_amount=Decimal('999.00'),
            start_month=date(2026, 1, 1),
        )


class AssistantOrchestratorTest(AssistantBaseTestCase):
    def test_1_local_fallback_when_api_key_unset(self):
        with mock.patch.dict(os.environ, {'GEMINI_API_KEY': ''}, clear=False):
            result = run_assistant_turn(
                household=self.household,
                user=self.user,
                message='Como está o resumo de janeiro e os meus cartões?',
                month_key='2026-01',
            )

        self.assertEqual(result['mode'], 'local_fallback')
        self.assertEqual(result['model'], 'local-db')
        self.assertEqual(result['actions'], [])
        self.assertIn('get_month_summary', result['tools_used'])
        self.assertIn('get_cards_and_projection', result['tools_used'])
        self.assertTrue(len(result['sources']) >= 1)
        # Real DB totals: income 8.000,00, expenses 1.400,50, paid 150,00, remaining 1.250,50
        self.assertIn('8.000,00', result['answer'])
        self.assertIn('1.400,50', result['answer'])
        self.assertIn('1.250,50', result['answer'])
        self.assertNotIn('Conta secreta vizinho', result['answer'])

    def test_2_model_fallback_chain_and_local_fallback_when_both_fail(self):
        attempted_urls: list[str] = []

        def requester_fallback_succeeds(url: str, payload: dict, headers: dict) -> dict:
            attempted_urls.append(url)
            self.assertEqual(headers.get('x-goog-api-key'), 'synthetic-test-token-1')
            self.assertNotIn('synthetic-test-token-1', url)
            if 'gemini-2.5-flash' in url:
                raise urllib.error.HTTPError(
                    url=url,
                    code=503,
                    msg='Service Unavailable',
                    hdrs=None,
                    fp=None,
                )
            return {
                'candidates': [
                    {
                        'content': {
                            'role': 'model',
                            'parts': [{'text': 'Resposta via modelo reserva 2.0.'}],
                        }
                    }
                ]
            }

        with mock.patch.dict(
            os.environ,
            {
                'GEMINI_API_KEY': 'synthetic-test-token-1',
                'GEMINI_MODEL': 'gemini-2.5-flash',
                'GEMINI_FALLBACK_MODEL': 'gemini-2.0-flash',
            },
            clear=False,
        ):
            res_ok = run_assistant_turn(
                household=self.household,
                user=self.user,
                message='Oi, tudo bem?',
                month_key='2026-01',
                requester=requester_fallback_succeeds,
            )

        self.assertEqual(res_ok['mode'], 'gemini')
        self.assertEqual(res_ok['model'], 'gemini-2.0-flash')
        self.assertEqual(res_ok['answer'], 'Resposta via modelo reserva 2.0.')
        self.assertEqual(len(attempted_urls), 2)
        self.assertIn('gemini-2.5-flash', attempted_urls[0])
        self.assertIn('gemini-2.0-flash', attempted_urls[1])

        both_failed_urls: list[str] = []

        def requester_both_fail(url: str, payload: dict, headers: dict) -> dict:
            both_failed_urls.append(url)
            raise urllib.error.HTTPError(
                url=url,
                code=503,
                msg='Service Unavailable',
                hdrs=None,
                fp=None,
            )

        with mock.patch.dict(
            os.environ,
            {
                'GEMINI_API_KEY': 'synthetic-test-token-1',
                'GEMINI_MODEL': 'gemini-2.5-flash',
                'GEMINI_FALLBACK_MODEL': 'gemini-2.0-flash',
            },
            clear=False,
        ):
            res_local = run_assistant_turn(
                household=self.household,
                user=self.user,
                message='Qual meu saldo de janeiro?',
                month_key='2026-01',
                requester=requester_both_fail,
            )

        self.assertEqual(len(both_failed_urls), 2)
        self.assertEqual(res_local['mode'], 'local_fallback')
        self.assertEqual(res_local['model'], 'local-db')
        self.assertIn('8.000,00', res_local['answer'])

    def test_3_multi_round_function_calling_preserves_thought_signature_and_deduplicates(self):
        captured_payloads: list[dict] = []
        round_1_parts = [
            {
                'thought': True,
                'text': 'Pensamento interno não exibido ao usuário.',
                'thoughtSignature': 'opaque-sig-gemini25-r1-thought',
            },
            {
                'functionCall': {
                    'name': 'create_plan_item',
                    'args': {
                        'name': 'Academia Mensal',
                        'direction': 'expense',
                        'debt_type': 'fixed',
                        'default_amount': '189,90',
                        'due_day': 8,
                        'owner': 'shared',
                        'start_month': '2026-01',
                    },
                },
                'thoughtSignature': 'opaque-sig-gemini25-r1-fc1',
            },
            {
                'functionCall': {
                    'name': 'mark_item_paid',
                    'args': {
                        'item_id': self.card.pk,
                        'month': '2026-01',
                        'is_paid': True,
                    },
                },
                'thoughtSignature': 'opaque-sig-gemini25-r1-fc2',
            },
        ]
        round_2_parts = [
            {
                'functionCall': {
                    'name': 'create_plan_item',
                    'args': {
                        'name': '  academia   mensal ',
                        'direction': 'expense',
                        'debt_type': 'fixed',
                        'default_amount': '189.90',
                        'start_month': '2026-01',
                    },
                },
                'thoughtSignature': 'opaque-sig-gemini25-r2-dup',
            },
        ]

        def multi_round_requester(url: str, payload: dict, headers: dict) -> dict:
            captured_payloads.append(copy.deepcopy(payload))
            call_num = len(captured_payloads)
            if call_num == 1:
                return {'candidates': [{'content': {'role': 'model', 'parts': round_1_parts}}]}
            if call_num == 2:
                return {'candidates': [{'content': {'role': 'model', 'parts': round_2_parts}}]}
            return {
                'candidates': [
                    {
                        'content': {
                            'role': 'model',
                            'parts': [
                                {'thought': True, 'text': 'Raciocínio final interno.'},
                                {
                                    'text': (
                                        'Academia Mensal (R$ 189,90) lançada, Cartão Nubank '
                                        'marcado como pago e duplicidade evitada.'
                                    )
                                },
                            ],
                        }
                    }
                ]
            }

        with mock.patch.dict(
            os.environ,
            {
                'GEMINI_API_KEY': 'synthetic-test-token-2',
                'GEMINI_MODEL': 'gemini-2.5-flash',
            },
            clear=False,
        ):
            result = run_assistant_turn(
                household=self.household,
                user=self.user,
                message='Lance Academia Mensal de R$ 189,90 e marque o Cartão Nubank como pago.',
                month_key='2026-01',
                requester=multi_round_requester,
            )

        self.assertEqual(len(captured_payloads), 3)
        self.assertEqual(result['mode'], 'gemini')
        self.assertEqual(result['model'], 'gemini-2.5-flash')
        self.assertNotIn('Raciocínio final interno', result['answer'])
        self.assertIn('Academia Mensal', result['answer'])

        # Round 2 request MUST preserve round 1 candidate parts VERBATIM including thoughtSignature
        round_2_contents = captured_payloads[1]['contents']
        model_turn_r1 = round_2_contents[1]
        self.assertEqual(model_turn_r1['role'], 'model')
        self.assertEqual(model_turn_r1['parts'], round_1_parts)

        # Tool responses sent as role='user' with functionResponse
        tool_turn_r1 = round_2_contents[2]
        self.assertEqual(tool_turn_r1['role'], 'user')
        self.assertEqual(tool_turn_r1['parts'][0]['functionResponse']['name'], 'create_plan_item')
        self.assertTrue(
            tool_turn_r1['parts'][0]['functionResponse']['response']['result']['created']
        )
        self.assertEqual(tool_turn_r1['parts'][1]['functionResponse']['name'], 'mark_item_paid')

        # Round 3 tool response confirms deduplication on duplicate create_plan_item
        round_3_contents = captured_payloads[2]['contents']
        dedup_res = round_3_contents[4]['parts'][0]['functionResponse']['response']['result']
        self.assertTrue(dedup_res['deduplicated'])
        self.assertEqual(dedup_res['message'], 'Item ativo já existe no plano.')

        # Verify real DB persistence and zero duplicates
        created_qs = MonthlyPlanItem.objects.filter(
            household=self.household,
            name__iexact='Academia Mensal',
        )
        self.assertEqual(created_qs.count(), 1)
        created_item = created_qs.first()
        self.assertEqual(created_item.default_amount, Decimal('189.90'))
        self.assertEqual(created_item.due_day, 8)

        card_entry = MonthlyEntry.objects.get(
            household=self.household,
            item=self.card,
            month=date(2026, 1, 1),
        )
        self.assertTrue(card_entry.is_paid)

        action_types = [act['type'] for act in result['actions']]
        self.assertEqual(action_types, ['created', 'marked_paid'])
        self.assertEqual(result['tools_used'], ['create_plan_item', 'mark_item_paid'])

    def test_4_refuses_missing_amount_rejects_destructive_and_isolates_households(self):
        executor = ToolExecutor(
            household=self.household,
            user=self.user,
            default_month=date(2026, 1, 1),
        )

        # Never guesses missing amount
        missing_res = executor.execute(
            'create_plan_item',
            {
                'name': 'Seguro residencial',
                'direction': 'expense',
                'debt_type': 'fixed',
            },
        )
        self.assertTrue(missing_res.get('needs_clarification'))
        self.assertIn('default_amount', missing_res.get('missing', []))
        self.assertFalse(
            MonthlyPlanItem.objects.filter(
                household=self.household,
                name='Seguro residencial',
            ).exists()
        )

        # Explicitly rejects unknown/destructive tool names
        destructive_res = executor.execute('delete_plan_item', {'item_id': self.internet.pk})
        self.assertIn('error', destructive_res)
        self.assertTrue(MonthlyPlanItem.objects.filter(pk=self.internet.pk).exists())

        # Household isolation: cannot read, update, or mark items from another household
        detail_res = executor.execute('get_plan_item_detail', {'item_id': self.other_item.pk})
        self.assertIn('error', detail_res)

        search_res = executor.execute('search_plan_items', {'query': 'vizinho'})
        self.assertEqual(search_res['count'], 0)

        mark_res = executor.execute(
            'mark_item_paid',
            {'item_id': self.other_item.pk, 'month': '2026-01', 'is_paid': True},
        )
        self.assertIn('error', mark_res)

        amount_res = executor.execute(
            'update_month_amount',
            {'item_id': self.other_item.pk, 'month': '2026-01', 'amount': '10.00'},
        )
        self.assertIn('error', amount_res)

        self.assertFalse(
            MonthlyEntry.objects.filter(
                item=self.other_item,
                month=date(2026, 1, 1),
            ).exists()
        )

    def test_6_item_detail_and_update_month_amount_exact_decimal(self):
        executor = ToolExecutor(
            household=self.household,
            user=self.user,
            default_month=date(2026, 1, 1),
        )
        detail = executor.execute('get_plan_item_detail', {'item_id': self.card.pk})
        self.assertEqual(detail['id'], self.card.pk)
        self.assertEqual(detail['name'], 'Cartão Nubank')
        self.assertEqual(len(detail['entries']), 1)
        self.assertEqual(detail['entries'][0]['amount'], '1250.50')

        upd = executor.execute(
            'update_month_amount',
            {'item_id': self.card.pk, 'month': '2026-02', 'amount': '1.432,75'},
        )
        self.assertTrue(upd['updated'])
        self.assertEqual(upd['amount'], '1432.75')
        self.assertEqual(upd['amount_fmt'], '1.432,75')
        entry = MonthlyEntry.objects.get(
            household=self.household,
            item=self.card,
            month=date(2026, 2, 1),
        )
        self.assertEqual(entry.amount, Decimal('1432.75'))
        self.assertEqual(executor.actions[-1]['type'], 'updated_amount')
        self.assertEqual(executor.actions[-1]['url'], '/plano/?mes=2026-02')

    def test_7_get_card_statement_charges_tool_filters_and_isolates_household(self):
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='ai-ch-1',
            bill_month=date(2026, 1, 1),
            transaction_date=date(2025, 12, 18),
            description='PADARIA DA VILA',
            category='Dining',
            amount=Decimal('42.50'),
        )
        CardStatementCharge.objects.create(
            household=self.household,
            item=self.card,
            external_id='ai-ch-2',
            bill_month=date(2026, 1, 1),
            transaction_date=date(2025, 12, 20),
            description='POSTO ESTRELA',
            category='Transport',
            amount=Decimal('210.00'),
        )
        other_card = MonthlyPlanItem.objects.create(
            household=self.other_household,
            created_by=self.other_user,
            financial_owner=self.other_owner,
            name='Cartão Nubank Vizinho',
            direction=MonthlyPlanItem.EXPENSE,
            debt_type=MonthlyPlanItem.CARD,
            start_month=date(2026, 1, 1),
        )
        CardStatementCharge.objects.create(
            household=self.other_household,
            item=other_card,
            external_id='ai-ch-other',
            bill_month=date(2026, 1, 1),
            transaction_date=date(2025, 12, 21),
            description='PADARIA DA VILA',
            amount=Decimal('99.00'),
        )

        executor = ToolExecutor(
            household=self.household,
            user=self.user,
            default_month=date(2026, 1, 1),
        )
        res = executor.execute(
            'get_card_statement_charges',
            {'card_query': 'nubank', 'month': '2026-01', 'query': 'padaria'},
        )
        self.assertEqual(res['charges_count'], 1)
        self.assertEqual(res['charges_total_fmt'], '42,50')
        self.assertEqual(res['charges'][0]['description'], 'PADARIA DA VILA')


@override_settings(ROOT_URLCONF='ai.tests')
class AssistantChatViewTest(AssistantBaseTestCase):
    def test_5_chat_endpoint_auth_validation_and_json_contract(self):
        # Unauthenticated request redirects to login
        unauth_resp = self.client.post(
            '/ai/chat/',
            data=json.dumps({'message': 'Resumo'}),
            content_type='application/json',
        )
        self.assertEqual(unauth_resp.status_code, 302)
        self.assertIn('/login/', unauth_resp.url)

        self.client.force_login(self.user)

        # Empty message returns 400
        empty_resp = self.client.post(
            '/ai/chat/',
            data=json.dumps({'message': '   '}),
            content_type='application/json',
        )
        self.assertEqual(empty_resp.status_code, 400)

        # Invalid JSON returns 400
        bad_json_resp = self.client.post(
            '/ai/chat/',
            data='{not-json',
            content_type='application/json',
        )
        self.assertEqual(bad_json_resp.status_code, 400)

        # Valid POST returns exact JSON contract
        with mock.patch.dict(os.environ, {'GEMINI_API_KEY': ''}, clear=False):
            ok_resp = self.client.post(
                '/ai/chat/',
                data=json.dumps(
                    {
                        'message': 'Como está o mês de janeiro?',
                        'history': [
                            {'role': 'user', 'text': 'Oi'},
                            {'role': 'assistant', 'text': 'Olá! Como posso ajudar?'},
                        ],
                        'month': '2026-01',
                    }
                ),
                content_type='application/json',
            )

        self.assertEqual(ok_resp.status_code, 200)
        payload = ok_resp.json()
        self.assertEqual(
            set(payload.keys()),
            {'answer', 'mode', 'model', 'sources', 'actions', 'tools_used'},
        )
        self.assertEqual(payload['mode'], 'local_fallback')
        self.assertEqual(payload['model'], 'local-db')
        self.assertIsInstance(payload['answer'], str)
        self.assertIsInstance(payload['sources'], list)
        self.assertIsInstance(payload['actions'], list)
        self.assertIsInstance(payload['tools_used'], list)
        self.assertIn('8.000,00', payload['answer'])
