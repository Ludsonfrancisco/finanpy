import hashlib
import hmac
import json
import logging
import os
import re
import urllib.error
import urllib.request
from datetime import UTC, datetime

from django.http import HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from ai.channels import ChannelConfigurationError, handle_inbound_message
from ai.models import ChannelConversationState

logger = logging.getLogger(__name__)
channel_logger = logging.getLogger('lar_finance.channels')

_NON_DIGITS_RE = re.compile(r'\D+')
_DEFAULT_HTTP_TIMEOUT = 10
_META_GRAPH_API_VERSION = 'v25.0'


def _log_channel_event(event: str, *, channel: str, **fields) -> None:
    """Emit structured JSON channel diagnostics without PII, text, or tokens."""
    payload = {
        'timestamp': datetime.now(tz=UTC).isoformat(),
        'service': 'lar-finance-channels',
        'event': event,
        'channel': channel,
    }
    payload.update({k: v for k, v in fields.items() if v is not None})
    channel_logger.info(json.dumps(payload, ensure_ascii=False, separators=(',', ':')))


def _parse_csv_set(raw_value: str) -> set[str]:
    return {item.strip() for item in (raw_value or '').split(',') if item.strip()}


def _normalize_phone_digits(value: str) -> str:
    return _NON_DIGITS_RE.sub('', value or '')


def _parse_allowed_phone_numbers(raw_value: str) -> set[str]:
    numbers = set()
    for item in (raw_value or '').split(','):
        digits = _normalize_phone_digits(item)
        if not digits:
            continue
        numbers.add(digits)
        # Brazil mobile quirk: Meta webhooks may omit or include the 9th digit.
        if len(digits) == 13 and digits.startswith('55') and digits[4] == '9':
            numbers.add(digits[:4] + digits[5:])
        elif len(digits) == 12 and digits.startswith('55'):
            numbers.add(digits[:4] + '9' + digits[4:])
    return numbers


def _parse_json_body(request) -> dict | None:
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def send_telegram_message(
    *,
    chat_id: str,
    text: str,
    bot_token: str | None = None,
    timeout: int = _DEFAULT_HTTP_TIMEOUT,
) -> bool:
    token = (
        bot_token.strip()
        if bot_token is not None
        else os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    )
    if not token:
        return False

    url = f'https://api.telegram.org/bot{token}/sendMessage'
    body = json.dumps({'chat_id': str(chat_id), 'text': text}).encode('utf-8')
    req = urllib.request.Request(
        url,
        data=body,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return 200 <= getattr(response, 'status', 200) < 300
    except (urllib.error.URLError, TimeoutError, OSError):
        logger.warning('Falha ao enviar resposta via Telegram Bot API.')
        return False


def send_whatsapp_message(
    *,
    to: str,
    text: str,
    access_token: str | None = None,
    phone_number_id: str | None = None,
    timeout: int = _DEFAULT_HTTP_TIMEOUT,
) -> bool:
    token = (
        access_token.strip()
        if access_token is not None
        else os.environ.get('WHATSAPP_ACCESS_TOKEN', '').strip()
    )
    phone_id = (
        phone_number_id.strip()
        if phone_number_id is not None
        else os.environ.get('WHATSAPP_PHONE_NUMBER_ID', '').strip()
    )
    if not token or not phone_id:
        _log_channel_event(
            'whatsapp_send_skipped',
            channel='whatsapp',
            outcome='missing_credentials',
            has_token=bool(token),
            has_phone_id=bool(phone_id),
        )
        return False

    url = f'https://graph.facebook.com/{_META_GRAPH_API_VERSION}/{phone_id}/messages'
    payload = {
        'messaging_product': 'whatsapp',
        'to': str(to),
        'type': 'text',
        'text': {'body': text},
    }
    body = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {token}',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = getattr(response, 'status', 200)
            ok = 200 <= status < 300
            _log_channel_event(
                'whatsapp_send_ok' if ok else 'whatsapp_send_failed',
                channel='whatsapp',
                http_status=status,
            )
            return ok
    except urllib.error.HTTPError as exc:
        meta_error_code = None
        meta_error_subcode = None
        try:
            err_body = json.loads(exc.read().decode('utf-8') or '{}')
            err_obj = err_body.get('error') if isinstance(err_body, dict) else None
            if isinstance(err_obj, dict):
                if isinstance(err_obj.get('code'), int):
                    meta_error_code = err_obj['code']
                if isinstance(err_obj.get('error_subcode'), int):
                    meta_error_subcode = err_obj['error_subcode']
        except (ValueError, UnicodeDecodeError, OSError):
            pass
        _log_channel_event(
            'whatsapp_send_failed',
            channel='whatsapp',
            http_status=exc.code,
            meta_error_code=meta_error_code,
            meta_error_subcode=meta_error_subcode,
        )
        return False
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _log_channel_event(
            'whatsapp_send_failed',
            channel='whatsapp',
            error_type=type(exc).__name__,
        )
        return False


def _extract_meta_message(payload: dict) -> tuple[str, str] | None:
    entries = payload.get('entry')
    if not isinstance(entries, list) or not entries:
        return None
    first_entry = entries[0]
    if not isinstance(first_entry, dict):
        return None
    changes = first_entry.get('changes')
    if not isinstance(changes, list) or not changes:
        return None
    first_change = changes[0]
    if not isinstance(first_change, dict):
        return None
    value = first_change.get('value')
    if not isinstance(value, dict):
        return None
    messages = value.get('messages')
    if not isinstance(messages, list) or not messages:
        return None
    first_message = messages[0]
    if not isinstance(first_message, dict):
        return None

    sender_raw = first_message.get('from')
    text_obj = first_message.get('text')
    body = text_obj.get('body') if isinstance(text_obj, dict) else None
    if not isinstance(sender_raw, str) or not isinstance(body, str) or not body.strip():
        return None

    sender_digits = _normalize_phone_digits(sender_raw)
    if not sender_digits:
        return None
    return sender_digits, body.strip()


def _extract_evolution_message(payload: dict) -> tuple[str, str] | None:
    data = payload.get('data')
    if not isinstance(data, dict):
        return None
    key = data.get('key')
    if not isinstance(key, dict) or key.get('fromMe'):
        return None
    remote_jid = key.get('remoteJid')
    if not isinstance(remote_jid, str) or not remote_jid.strip():
        return None
    if remote_jid.endswith('@g.us'):
        return None

    message = data.get('message')
    if not isinstance(message, dict):
        return None
    text = message.get('conversation')
    if not isinstance(text, str) or not text.strip():
        extended = message.get('extendedTextMessage')
        if isinstance(extended, dict):
            text = extended.get('text')

    if not isinstance(text, str) or not text.strip():
        return None

    sender_digits = _normalize_phone_digits(remote_jid.split('@', 1)[0])
    if not sender_digits:
        return None
    return sender_digits, text.strip()


def _verify_meta_signature(raw_body: bytes, provided_signature: str, app_secret: str) -> bool:
    if not provided_signature:
        return False
    digest = hmac.new(app_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    expected = f'sha256={digest}'
    return hmac.compare_digest(provided_signature, expected)


@method_decorator(csrf_exempt, name='dispatch')
class TelegramWebhookView(View):
    assistant_runner = None
    message_sender = None

    def dispatch_reply(self, *, chat_id: str, text: str) -> bool:
        bot_token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
        if self.message_sender is not None:
            return self.message_sender(chat_id=chat_id, text=text, bot_token=bot_token)
        return send_telegram_message(chat_id=chat_id, text=text, bot_token=bot_token)

    def post(self, request, *args, **kwargs):
        expected_secret = os.environ.get('TELEGRAM_WEBHOOK_SECRET', '').strip()
        if not expected_secret:
            return JsonResponse(
                {'ok': False, 'error': 'Webhook do Telegram não configurado.'},
                status=503,
            )

        provided_secret = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
        if not hmac.compare_digest(provided_secret, expected_secret):
            return JsonResponse(
                {'ok': False, 'error': 'Token de verificação inválido.'},
                status=403,
            )

        payload = _parse_json_body(request)
        if payload is None:
            return JsonResponse(
                {'ok': False, 'error': 'Payload JSON inválido.'},
                status=400,
            )

        message = payload.get('message')
        if not isinstance(message, dict):
            return JsonResponse({'ok': True, 'ignored': True}, status=200)

        chat = message.get('chat')
        chat_id = chat.get('id') if isinstance(chat, dict) else None
        text = message.get('text')
        if chat_id is None or not isinstance(text, str) or not text.strip():
            return JsonResponse({'ok': True, 'ignored': True}, status=200)

        chat_id_str = str(chat_id).strip()
        allowed_chat_ids = _parse_csv_set(os.environ.get('TELEGRAM_ALLOWED_CHAT_IDS', ''))
        if not allowed_chat_ids or chat_id_str not in allowed_chat_ids:
            return JsonResponse({'ok': True, 'ignored': 'unauthorized'}, status=200)

        try:
            outcome = handle_inbound_message(
                channel=ChannelConversationState.TELEGRAM,
                chat_id=chat_id_str,
                text=text.strip(),
                assistant_runner=self.assistant_runner,
            )
        except ChannelConfigurationError:
            return JsonResponse(
                {'ok': False, 'error': 'Lar padrão não configurado.'},
                status=503,
            )

        self.dispatch_reply(chat_id=chat_id_str, text=outcome['reply'])
        return JsonResponse({'ok': True, 'reply': outcome['reply']}, status=200)


@method_decorator(csrf_exempt, name='dispatch')
class WhatsAppWebhookView(View):
    assistant_runner = None
    message_sender = None

    def dispatch_reply(self, *, to: str, text: str) -> bool:
        access_token = os.environ.get('WHATSAPP_ACCESS_TOKEN', '').strip()
        phone_number_id = os.environ.get('WHATSAPP_PHONE_NUMBER_ID', '').strip()
        if not (access_token and phone_number_id):
            return False
        sender = self.message_sender or send_whatsapp_message
        return sender(
            to=to,
            text=text,
            access_token=access_token,
            phone_number_id=phone_number_id,
        )

    def get(self, request, *args, **kwargs):
        mode = request.GET.get('hub.mode', '')
        verify_token = request.GET.get('hub.verify_token', '')
        challenge = request.GET.get('hub.challenge', '')
        expected_token = os.environ.get('WHATSAPP_VERIFY_TOKEN', '').strip()

        if (
            expected_token
            and mode == 'subscribe'
            and hmac.compare_digest(verify_token, expected_token)
        ):
            _log_channel_event('verify_ok', channel='whatsapp', http_status=200)
            return HttpResponse(challenge, content_type='text/plain', status=200)

        _log_channel_event(
            'verify_failed',
            channel='whatsapp',
            http_status=403,
            has_expected_token=bool(expected_token),
        )
        return HttpResponse('Forbidden', content_type='text/plain', status=403)

    def post(self, request, *args, **kwargs):
        payload = _parse_json_body(request)
        if payload is None:
            _log_channel_event(
                'invalid_json', channel='whatsapp', http_status=400
            )
            return JsonResponse(
                {'ok': False, 'error': 'Payload JSON inválido.'},
                status=400,
            )

        is_meta = 'entry' in payload or payload.get('object') == 'whatsapp_business_account'
        is_evolution = isinstance(payload.get('data'), dict)

        if is_meta:
            app_secret = os.environ.get('WHATSAPP_APP_SECRET', '').strip()
            if app_secret:
                signature = request.headers.get('X-Hub-Signature-256', '')
                if not _verify_meta_signature(request.body, signature, app_secret):
                    _log_channel_event(
                        'invalid_signature',
                        channel='whatsapp',
                        provider='meta',
                        http_status=403,
                    )
                    return JsonResponse(
                        {'ok': False, 'error': 'Assinatura do webhook inválida.'},
                        status=403,
                    )
            extracted = _extract_meta_message(payload)
        elif is_evolution:
            expected_secret = os.environ.get('WHATSAPP_WEBHOOK_SECRET', '').strip()
            if not expected_secret:
                return JsonResponse(
                    {'ok': False, 'error': 'Webhook do WhatsApp não configurado.'},
                    status=503,
                )
            provided_secret = request.headers.get('X-Webhook-Secret', '')
            if not hmac.compare_digest(provided_secret, expected_secret):
                _log_channel_event(
                    'invalid_signature',
                    channel='whatsapp',
                    provider='evolution',
                    http_status=403,
                )
                return JsonResponse(
                    {'ok': False, 'error': 'Segredo do webhook inválido.'},
                    status=403,
                )
            extracted = _extract_evolution_message(payload)
        else:
            _log_channel_event(
                'ignored', channel='whatsapp', outcome='unknown_payload'
            )
            return JsonResponse({'ok': True, 'ignored': True}, status=200)

        if extracted is None:
            _log_channel_event(
                'ignored', channel='whatsapp', outcome='non_text_or_status'
            )
            return JsonResponse({'ok': True, 'ignored': True}, status=200)

        sender_digits, text = extracted
        allowed_numbers = _parse_allowed_phone_numbers(
            os.environ.get('WHATSAPP_ALLOWED_NUMBERS', '')
        )
        if not allowed_numbers or sender_digits not in allowed_numbers:
            _log_channel_event(
                'unauthorized',
                channel='whatsapp',
                has_allowlist=bool(allowed_numbers),
            )
            return JsonResponse({'ok': True, 'ignored': 'unauthorized'}, status=200)

        try:
            outcome = handle_inbound_message(
                channel=ChannelConversationState.WHATSAPP,
                chat_id=sender_digits,
                text=text,
                assistant_runner=self.assistant_runner,
            )
        except ChannelConfigurationError:
            _log_channel_event(
                'missing_household', channel='whatsapp', http_status=503
            )
            return JsonResponse(
                {'ok': False, 'error': 'Lar padrão não configurado.'},
                status=503,
            )

        reply_sent = self.dispatch_reply(to=sender_digits, text=outcome['reply'])
        _log_channel_event(
            'processed',
            channel='whatsapp',
            http_status=200,
            reply_sent=bool(reply_sent),
        )
        return JsonResponse({'ok': True, 'reply': outcome['reply']}, status=200)
