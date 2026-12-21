import hashlib
import hmac
import json
import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from ai.channels import (
    MAX_HISTORY_MESSAGES,
    MAX_REPLY_CHARS,
    format_channel_reply,
    handle_inbound_message,
    resolve_default_household_and_user,
)
from ai.models import ChannelConversationState
from ai.webhooks import TelegramWebhookView, WhatsAppWebhookView
from households.models import Household, HouseholdMembership

User = get_user_model()


def _build_meta_signature(raw_body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    return f'sha256={digest}'


class ChannelHelpersTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            email='canal-a@example.test',
            password='synthetic-password-1',
        )
        self.household_a = Household.objects.create(name='Lar Canal A')
        HouseholdMembership.objects.create(
            household=self.household_a,
            user=self.user_a,
        )

        self.user_b = User.objects.create_user(
            email='canal-b@example.test',
            password='synthetic-password-2',
        )
        self.household_b = Household.objects.create(name='Lar Canal B')
        HouseholdMembership.objects.create(
            household=self.household_b,
            user=self.user_b,
        )

    def test_resolve_default_household_uses_env_var_when_configured(self):
        with patch.dict(
            os.environ,
            {'LAR_FINANCE_HOUSEHOLD_ID': str(self.household_b.pk)},
            clear=False,
        ):
            household, user = resolve_default_household_and_user()

        self.assertEqual(household.pk, self.household_b.pk)
        self.assertEqual(user.pk, self.user_b.pk)

    def test_format_channel_reply_formats_actions_truncates_and_scrubs_tokens(self):
        long_answer = 'Resumo financeiro: ' + ('A' * 4000)
        truncated = format_channel_reply({'answer': long_answer, 'actions': []})
        self.assertLessEqual(len(truncated), MAX_REPLY_CHARS)
        self.assertTrue(truncated.endswith('...'))

        formatted = format_channel_reply(
            {
                'answer': 'Lançamento salvo com Bearer synthetic-test-token-12345.',
                'actions': [
                    {'summary': 'Despesa Mercado R$ 120,50 registrada'},
                    'Saldo atualizado',
                ],
            }
        )
        self.assertIn('✓ Despesa Mercado R$ 120,50 registrada', formatted)
        self.assertIn('✓ Saldo atualizado', formatted)
        self.assertNotIn('synthetic-test-token-12345', formatted)

    def test_limpar_and_reset_clear_conversation_history_without_calling_assistant(self):
        ChannelConversationState.objects.create(
            household=self.household_a,
            channel=ChannelConversationState.TELEGRAM,
            external_chat_id='9001',
            history=[
                {'role': 'user', 'text': 'Quanto gastei em mercado?'},
                {'role': 'model', 'text': 'Você gastou R$ 350,00.'},
            ],
        )
        runner_calls = []

        def fake_runner(**kwargs):
            runner_calls.append(kwargs)
            return {'answer': 'Não deveria chamar', 'actions': []}

        outcome = handle_inbound_message(
            channel=ChannelConversationState.TELEGRAM,
            chat_id='9001',
            text='/limpar',
            household=self.household_a,
            user=self.user_a,
            assistant_runner=fake_runner,
        )

        self.assertEqual(runner_calls, [])
        self.assertIn('Histórico da conversa limpo', outcome['reply'])
        state = ChannelConversationState.objects.get(
            household=self.household_a,
            channel=ChannelConversationState.TELEGRAM,
            external_chat_id='9001',
        )
        self.assertEqual(state.history, [])

        state.history = [{'role': 'user', 'text': 'Oi'}]
        state.save(update_fields=['history'])

        outcome_reset = handle_inbound_message(
            channel=ChannelConversationState.TELEGRAM,
            chat_id='9001',
            text='/reset',
            household=self.household_a,
            user=self.user_a,
            assistant_runner=fake_runner,
        )
        self.assertEqual(runner_calls, [])
        self.assertIn('Histórico da conversa limpo', outcome_reset['reply'])
        state.refresh_from_db()
        self.assertEqual(state.history, [])


class TelegramWebhookViewTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            email='telegram-owner@example.test',
            password='synthetic-password-1',
        )
        self.household = Household.objects.create(name='Lar Telegram')
        HouseholdMembership.objects.create(
            household=self.household,
            user=self.user,
        )

    def _post_telegram(self, payload: dict, *, secret_header: str | None = None, view=None):
        headers = {}
        if secret_header is not None:
            headers['HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN'] = secret_header
        request = self.factory.post(
            '/ai/webhooks/telegram/',
            data=json.dumps(payload),
            content_type='application/json',
            **headers,
        )
        target_view = view or TelegramWebhookView.as_view()
        return target_view(request)

    def test_missing_webhook_secret_env_returns_503(self):
        with patch.dict(os.environ, {'TELEGRAM_WEBHOOK_SECRET': ''}, clear=False):
            response = self._post_telegram({'message': {'chat': {'id': 101}, 'text': 'Oi'}})
        self.assertEqual(response.status_code, 503)

    def test_wrong_webhook_secret_returns_403(self):
        with patch.dict(
            os.environ,
            {'TELEGRAM_WEBHOOK_SECRET': 'synthetic-webhook-secret-1'},
            clear=False,
        ):
            response = self._post_telegram(
                {'message': {'chat': {'id': 101}, 'text': 'Oi'}},
                secret_header='synthetic-wrong-secret',
            )
        self.assertEqual(response.status_code, 403)

    def test_non_text_update_is_ignored(self):
        runner_calls = []

        def fake_runner(**kwargs):
            runner_calls.append(kwargs)
            return {'answer': 'unused', 'actions': []}

        view = TelegramWebhookView.as_view(assistant_runner=fake_runner)
        with patch.dict(
            os.environ,
            {
                'TELEGRAM_WEBHOOK_SECRET': 'synthetic-webhook-secret-1',
                'TELEGRAM_ALLOWED_CHAT_IDS': '101',
            },
            clear=False,
        ):
            response = self._post_telegram(
                {'message': {'chat': {'id': 101}, 'photo': [{'file_id': 'synthetic-photo-1'}]}},
                secret_header='synthetic-webhook-secret-1',
                view=view,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {'ok': True, 'ignored': True})
        self.assertEqual(runner_calls, [])

    def test_unauthorized_chat_id_is_ignored_without_calling_assistant_or_writing_db(self):
        runner_calls = []
        sent_messages = []

        def fake_runner(**kwargs):
            runner_calls.append(kwargs)
            return {'answer': 'unused', 'actions': []}

        def fake_sender(**kwargs):
            sent_messages.append(kwargs)
            return True

        view = TelegramWebhookView.as_view(
            assistant_runner=fake_runner,
            message_sender=fake_sender,
        )
        with patch.dict(
            os.environ,
            {
                'TELEGRAM_WEBHOOK_SECRET': 'synthetic-webhook-secret-1',
                'TELEGRAM_ALLOWED_CHAT_IDS': '101,202',
                'TELEGRAM_BOT_TOKEN': 'synthetic-bot-token-1',
            },
            clear=False,
        ):
            response = self._post_telegram(
                {'message': {'chat': {'id': 999}, 'text': 'Qual meu saldo?'}},
                secret_header='synthetic-webhook-secret-1',
                view=view,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {'ok': True, 'ignored': 'unauthorized'})
        self.assertEqual(runner_calls, [])
        self.assertEqual(sent_messages, [])
        self.assertEqual(ChannelConversationState.objects.count(), 0)

    def test_authorized_chat_invokes_assistant_rolls_6_message_history_and_sends_reply(self):
        runner_calls = []
        sent_messages = []

        def fake_runner(*, household, user, message, history, month_key=None):
            runner_calls.append(
                {
                    'household_id': household.pk,
                    'user_id': user.pk,
                    'message': message,
                    'history': list(history),
                    'month_key': month_key,
                }
            )
            return {
                'answer': f'Resposta para: {message}',
                'mode': 'live',
                'model': 'gemini-test',
                'sources': [],
                'actions': [{'summary': f'Ação confirmada ({message})'}],
                'tools_used': ['create_transaction'],
            }

        def fake_sender(*, chat_id, text, bot_token):
            sent_messages.append({'chat_id': chat_id, 'text': text, 'bot_token': bot_token})
            return True

        view = TelegramWebhookView.as_view(
            assistant_runner=fake_runner,
            message_sender=fake_sender,
        )
        env = {
            'TELEGRAM_WEBHOOK_SECRET': 'synthetic-webhook-secret-1',
            'TELEGRAM_ALLOWED_CHAT_IDS': '101, 202',
            'TELEGRAM_BOT_TOKEN': 'synthetic-bot-token-1',
            'LAR_FINANCE_HOUSEHOLD_ID': str(self.household.pk),
        }

        with patch.dict(os.environ, env, clear=False):
            for idx in range(1, 5):
                response = self._post_telegram(
                    {'message': {'chat': {'id': 101}, 'text': f'Mensagem {idx}'}},
                    secret_header='synthetic-webhook-secret-1',
                    view=view,
                )
                self.assertEqual(response.status_code, 200)
                body = json.loads(response.content)
                self.assertTrue(body['ok'])
                self.assertIn(f'Resposta para: Mensagem {idx}', body['reply'])
                self.assertIn(f'✓ Ação confirmada (Mensagem {idx})', body['reply'])

        self.assertEqual(len(runner_calls), 4)
        self.assertEqual(runner_calls[0]['household_id'], self.household.pk)
        self.assertEqual(runner_calls[0]['user_id'], self.user.pk)
        self.assertEqual(runner_calls[0]['history'], [])
        self.assertEqual(len(runner_calls[3]['history']), MAX_HISTORY_MESSAGES)

        self.assertEqual(len(sent_messages), 4)
        self.assertEqual(sent_messages[-1]['chat_id'], '101')
        self.assertEqual(sent_messages[-1]['bot_token'], 'synthetic-bot-token-1')
        self.assertIn('✓ Ação confirmada (Mensagem 4)', sent_messages[-1]['text'])

        state = ChannelConversationState.objects.get(
            household=self.household,
            channel=ChannelConversationState.TELEGRAM,
            external_chat_id='101',
        )
        self.assertEqual(len(state.history), MAX_HISTORY_MESSAGES)
        self.assertEqual(state.history[0], {'role': 'user', 'text': 'Mensagem 2'})
        self.assertEqual(state.history[-1], {'role': 'model', 'text': 'Resposta para: Mensagem 4'})

        # /limpar resets state via webhook without invoking assistant again
        with patch.dict(os.environ, env, clear=False):
            reset_response = self._post_telegram(
                {'message': {'chat': {'id': 101}, 'text': '/limpar'}},
                secret_header='synthetic-webhook-secret-1',
                view=view,
            )
        self.assertEqual(reset_response.status_code, 200)
        self.assertEqual(len(runner_calls), 4)
        state.refresh_from_db()
        self.assertEqual(state.history, [])


class WhatsAppWebhookViewTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_user(
            email='whatsapp-owner@example.test',
            password='synthetic-password-1',
        )
        self.household = Household.objects.create(name='Lar WhatsApp')
        HouseholdMembership.objects.create(
            household=self.household,
            user=self.user,
        )

    def test_meta_get_verification_challenge_valid_and_invalid(self):
        view = WhatsAppWebhookView.as_view()
        with patch.dict(
            os.environ,
            {'WHATSAPP_VERIFY_TOKEN': 'synthetic-verify-token-1'},
            clear=False,
        ):
            ok_req = self.factory.get(
                '/ai/webhooks/whatsapp/',
                {
                    'hub.mode': 'subscribe',
                    'hub.verify_token': 'synthetic-verify-token-1',
                    'hub.challenge': 'challenge-987654',
                },
            )
            ok_resp = view(ok_req)
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.content.decode('utf-8'), 'challenge-987654')

            bad_req = self.factory.get(
                '/ai/webhooks/whatsapp/',
                {
                    'hub.mode': 'subscribe',
                    'hub.verify_token': 'synthetic-wrong-token',
                    'hub.challenge': 'challenge-987654',
                },
            )
            bad_resp = view(bad_req)
            self.assertEqual(bad_resp.status_code, 403)

    def test_meta_post_hmac_signature_validation_and_outbound_dispatch(self):
        meta_payload = {
            'object': 'whatsapp_business_account',
            'entry': [
                {
                    'changes': [
                        {
                            'value': {
                                'messages': [
                                    {
                                        'from': '5511999990001',
                                        'type': 'text',
                                        'text': {'body': 'Gastei 45 no café'},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ],
        }
        raw_body = json.dumps(meta_payload).encode('utf-8')
        app_secret = 'synthetic-app-secret-1'
        valid_sig = _build_meta_signature(raw_body, app_secret)

        runner_calls = []
        sent_messages = []

        def fake_runner(*, household, user, message, history, month_key=None):
            runner_calls.append(message)
            return {
                'answer': 'Café registrado com sucesso.',
                'mode': 'live',
                'model': 'gemini-test',
                'sources': [],
                'actions': [{'summary': 'Despesa Café R$ 45,00 criada'}],
                'tools_used': ['create_transaction'],
            }

        def fake_sender(*, to, text, access_token, phone_number_id):
            sent_messages.append(
                {
                    'to': to,
                    'text': text,
                    'access_token': access_token,
                    'phone_number_id': phone_number_id,
                }
            )
            return True

        view = WhatsAppWebhookView.as_view(
            assistant_runner=fake_runner,
            message_sender=fake_sender,
        )
        env = {
            'WHATSAPP_APP_SECRET': app_secret,
            'WHATSAPP_ALLOWED_NUMBERS': '+55 (11) 99999-0001',
            'WHATSAPP_ACCESS_TOKEN': 'synthetic-access-token-1',
            'WHATSAPP_PHONE_NUMBER_ID': 'synthetic-phone-id-1',
            'LAR_FINANCE_HOUSEHOLD_ID': str(self.household.pk),
        }

        with patch.dict(os.environ, env, clear=False):
            invalid_req = self.factory.post(
                '/ai/webhooks/whatsapp/',
                data=raw_body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256='sha256=deadbeef',
            )
            invalid_resp = view(invalid_req)
            self.assertEqual(invalid_resp.status_code, 403)
            self.assertEqual(runner_calls, [])
            self.assertEqual(ChannelConversationState.objects.count(), 0)

            valid_req = self.factory.post(
                '/ai/webhooks/whatsapp/',
                data=raw_body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=valid_sig,
            )
            valid_resp = view(valid_req)
            self.assertEqual(valid_resp.status_code, 200)
            body = json.loads(valid_resp.content)
            self.assertTrue(body['ok'])
            self.assertIn('Café registrado com sucesso.', body['reply'])
            self.assertIn('✓ Despesa Café R$ 45,00 criada', body['reply'])

        self.assertEqual(runner_calls, ['Gastei 45 no café'])
        self.assertEqual(len(sent_messages), 1)
        self.assertEqual(sent_messages[0]['to'], '5511999990001')
        self.assertEqual(sent_messages[0]['access_token'], 'synthetic-access-token-1')
        self.assertEqual(sent_messages[0]['phone_number_id'], 'synthetic-phone-id-1')

    def test_evolution_post_secret_header_and_whitelist_enforcement(self):
        evolution_payload = {
            'event': 'messages.upsert',
            'data': {
                'key': {
                    'remoteJid': '5511988887777@s.whatsapp.net',
                    'fromMe': False,
                },
                'message': {
                    'extendedTextMessage': {
                        'text': 'Qual o resumo do mês?',
                    }
                },
            },
        }
        unauthorized_payload = {
            'event': 'messages.upsert',
            'data': {
                'key': {
                    'remoteJid': '5511900000000@s.whatsapp.net',
                    'fromMe': False,
                },
                'message': {
                    'conversation': 'Me mostra tudo',
                },
            },
        }

        runner_calls = []

        def fake_runner(*, household, user, message, history, month_key=None):
            runner_calls.append(message)
            return {
                'answer': 'Saldo consolidado do mês: R$ 2.500,00.',
                'mode': 'live',
                'model': 'gemini-test',
                'sources': [],
                'actions': [],
                'tools_used': ['get_monthly_summary'],
            }

        view = WhatsAppWebhookView.as_view(assistant_runner=fake_runner)
        env = {
            'WHATSAPP_WEBHOOK_SECRET': 'synthetic-webhook-secret-1',
            'WHATSAPP_ALLOWED_NUMBERS': '5511988887777',
            'WHATSAPP_ACCESS_TOKEN': '',
            'WHATSAPP_PHONE_NUMBER_ID': '',
            'LAR_FINANCE_HOUSEHOLD_ID': str(self.household.pk),
        }

        with patch.dict(os.environ, env, clear=False):
            # Wrong secret -> 403
            bad_secret_req = self.factory.post(
                '/ai/webhooks/whatsapp/',
                data=json.dumps(evolution_payload),
                content_type='application/json',
                HTTP_X_WEBHOOK_SECRET='synthetic-wrong-secret',
            )
            self.assertEqual(view(bad_secret_req).status_code, 403)

            # Valid secret, unauthorized number -> ignored, no assistant call, no DB write
            unauth_req = self.factory.post(
                '/ai/webhooks/whatsapp/',
                data=json.dumps(unauthorized_payload),
                content_type='application/json',
                HTTP_X_WEBHOOK_SECRET='synthetic-webhook-secret-1',
            )
            unauth_resp = view(unauth_req)
            self.assertEqual(unauth_resp.status_code, 200)
            self.assertEqual(
                json.loads(unauth_resp.content),
                {'ok': True, 'ignored': 'unauthorized'},
            )
            self.assertEqual(runner_calls, [])
            self.assertEqual(ChannelConversationState.objects.count(), 0)

            # Valid secret, authorized number -> processed and persisted
            ok_req = self.factory.post(
                '/ai/webhooks/whatsapp/',
                data=json.dumps(evolution_payload),
                content_type='application/json',
                HTTP_X_WEBHOOK_SECRET='synthetic-webhook-secret-1',
            )
            ok_resp = view(ok_req)
            self.assertEqual(ok_resp.status_code, 200)
            body = json.loads(ok_resp.content)
            self.assertTrue(body['ok'])
            self.assertEqual(body['reply'], 'Saldo consolidado do mês: R$ 2.500,00.')

        self.assertEqual(runner_calls, ['Qual o resumo do mês?'])
        state = ChannelConversationState.objects.get(
            household=self.household,
            channel=ChannelConversationState.WHATSAPP,
            external_chat_id='5511988887777',
        )
        self.assertEqual(len(state.history), 2)

    def test_whatsapp_brazil_ninth_digit_variants_in_allowlist(self):
        from ai.webhooks import _parse_allowed_phone_numbers

        with_nine = _parse_allowed_phone_numbers('5527992494417')
        self.assertIn('5527992494417', with_nine)
        self.assertIn('552792494417', with_nine)

        without_nine = _parse_allowed_phone_numbers('552792494417')
        self.assertIn('552792494417', without_nine)
        self.assertIn('5527992494417', without_nine)

    def test_send_whatsapp_message_uses_v25_and_logs_safe_meta_error(self):
        import io
        import urllib.error

        from ai.webhooks import send_whatsapp_message

        secret_token = 'synthetic-secret-token-xyz'
        phone_number = '5527992494417'
        message_text = 'Segredo financeiro confidencial'
        error_payload = json.dumps(
            {
                'error': {
                    'message': f'Refused for {phone_number} with {secret_token}',
                    'type': 'OAuthException',
                    'code': 131042,
                    'error_subcode': 2388001,
                }
            }
        ).encode('utf-8')
        captured_urls = []

        def fake_urlopen(req, timeout=10):
            captured_urls.append(req.full_url)
            raise urllib.error.HTTPError(
                req.full_url,
                400,
                'Bad Request',
                hdrs={},
                fp=io.BytesIO(error_payload),
            )

        with (
            patch('ai.webhooks.urllib.request.urlopen', side_effect=fake_urlopen),
            self.assertLogs('lar_finance.channels', level='INFO') as cm,
        ):
            ok = send_whatsapp_message(
                to=phone_number,
                text=message_text,
                access_token=secret_token,
                phone_number_id='1517107971485722',
            )

        self.assertFalse(ok)
        self.assertEqual(
            captured_urls,
            ['https://graph.facebook.com/v25.0/1517107971485722/messages'],
        )
        log_line = '\n'.join(cm.output)
        self.assertIn('"event":"whatsapp_send_failed"', log_line)
        self.assertIn('"http_status":400', log_line)
        self.assertIn('"meta_error_code":131042', log_line)
        self.assertIn('"meta_error_subcode":2388001', log_line)
        self.assertNotIn(secret_token, log_line)
        self.assertNotIn(phone_number, log_line)
        self.assertNotIn(message_text, log_line)

    def test_whatsapp_webhook_logs_structured_event_without_pii(self):
        secret_text = 'Quanto falta pagar este mes?'
        sender_digits = '5527992494417'
        meta_payload = {
            'object': 'whatsapp_business_account',
            'entry': [
                {
                    'changes': [
                        {
                            'value': {
                                'messages': [
                                    {
                                        'from': sender_digits,
                                        'type': 'text',
                                        'text': {'body': secret_text},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ],
        }
        view = WhatsAppWebhookView.as_view(
            assistant_runner=lambda **_kw: {
                'answer': 'Resposta privada R$ 1.234,56',
                'actions': [],
                'tools_used': [],
            },
            message_sender=lambda **_kw: True,
        )
        env = {
            'WHATSAPP_APP_SECRET': '',
            'WHATSAPP_ALLOWED_NUMBERS': sender_digits,
            'WHATSAPP_ACCESS_TOKEN': 'synthetic-tok',
            'WHATSAPP_PHONE_NUMBER_ID': '1517107971485722',
            'LAR_FINANCE_HOUSEHOLD_ID': str(self.household.pk),
        }
        with (
            patch.dict(os.environ, env, clear=False),
            self.assertLogs('lar_finance.channels', level='INFO') as cm,
        ):
            req = self.factory.post(
                '/ai/webhooks/whatsapp/',
                data=json.dumps(meta_payload),
                content_type='application/json',
            )
            resp = view(req)

        self.assertEqual(resp.status_code, 200)
        log_line = '\n'.join(cm.output)
        self.assertIn('"event":"processed"', log_line)
        self.assertIn('"reply_sent":true', log_line)
        self.assertNotIn(sender_digits, log_line)
        self.assertNotIn(secret_text, log_line)
        self.assertNotIn('1.234,56', log_line)
