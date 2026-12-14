import os
import re
import uuid

from ai.models import ChannelConversationState
from households.models import Household, HouseholdMembership

MAX_HISTORY_MESSAGES = 6
MAX_HISTORY_ENTRY_CHARS = 1000
MAX_REPLY_CHARS = 3800
RESET_COMMANDS = frozenset({'/limpar', '/reset'})
VALID_CHANNELS = frozenset({
    ChannelConversationState.TELEGRAM,
    ChannelConversationState.WHATSAPP,
})

_TOKEN_SCRUB_RE = re.compile(
    r'(?i)\b(?:bearer\s+[a-z0-9._\-]{8,}|(?:api[_-]?key|token|secret)\s*[:=]\s*[^\s,;]+)'
)


class ChannelConfigurationError(LookupError):
    """Raised when the default household or active user cannot be resolved."""


def _sanitize_text(value: str) -> str:
    cleaned = _TOKEN_SCRUB_RE.sub('[redigido]', value or '')
    return cleaned.strip()


def _sanitize_history(raw_history) -> list[dict[str, str]]:
    if not isinstance(raw_history, list):
        return []
    sanitized: list[dict[str, str]] = []
    for item in raw_history:
        if not isinstance(item, dict):
            continue
        role = item.get('role')
        text = item.get('text')
        if role not in {'user', 'model'} or not isinstance(text, str):
            continue
        cleaned = text.strip()
        if not cleaned:
            continue
        sanitized.append({'role': role, 'text': cleaned[:MAX_HISTORY_ENTRY_CHARS]})
    return sanitized[-MAX_HISTORY_MESSAGES:]


def _format_action_line(action) -> str:
    if isinstance(action, str):
        text = _sanitize_text(action)
    elif isinstance(action, dict):
        text = ''
        for key in ('summary', 'message', 'label', 'description', 'title'):
            candidate = action.get(key)
            if isinstance(candidate, str) and candidate.strip():
                text = _sanitize_text(candidate)
                break
        if not text:
            action_type = action.get('type') or action.get('action')
            if isinstance(action_type, str) and action_type.strip():
                text = _sanitize_text(action_type)
    else:
        text = ''

    if not text:
        return ''
    if text.startswith('✓'):
        return text
    return f'✓ {text}'


def resolve_default_household_and_user():
    raw_household_id = os.environ.get('LAR_FINANCE_HOUSEHOLD_ID', '').strip()
    active_households = Household.objects.filter(is_active=True)

    household = None
    if raw_household_id:
        if raw_household_id.isdigit():
            household = active_households.filter(pk=int(raw_household_id)).first()
        else:
            try:
                parsed_uuid = uuid.UUID(raw_household_id)
            except ValueError:
                parsed_uuid = None
            if parsed_uuid is not None:
                household = active_households.filter(uuid=parsed_uuid).first()
    else:
        household = active_households.order_by('pk').first()

    if household is None:
        raise ChannelConfigurationError('Nenhum lar ativo encontrado para o canal.')

    membership = (
        HouseholdMembership.objects.select_related('user')
        .filter(household=household, is_active=True, user__is_active=True)
        .order_by('pk')
        .first()
    )
    if membership is None:
        raise ChannelConfigurationError('Nenhum membro ativo encontrado no lar configurado.')

    return household, membership.user


def format_channel_reply(result: dict) -> str:
    if not isinstance(result, dict):
        return 'Não consegui processar sua solicitação agora.'

    answer = _sanitize_text(str(result.get('answer') or ''))
    raw_actions = result.get('actions') or []
    action_lines = []
    if isinstance(raw_actions, list):
        for action in raw_actions:
            line = _format_action_line(action)
            if line:
                action_lines.append(line)

    parts = []
    if answer:
        parts.append(answer)
    if action_lines:
        parts.append('\n'.join(action_lines))

    formatted = '\n\n'.join(parts).strip()
    if not formatted:
        formatted = 'Não consegui gerar uma resposta no momento.'

    if len(formatted) > MAX_REPLY_CHARS:
        formatted = formatted[: MAX_REPLY_CHARS - 3].rstrip() + '...'

    return formatted


def _is_reset_command(text: str) -> bool:
    stripped = (text or '').strip()
    if not stripped:
        return False
    first_token = stripped.split(maxsplit=1)[0].lower()
    base_command = first_token.split('@', 1)[0]
    return base_command in RESET_COMMANDS


def handle_inbound_message(
    *,
    channel: str,
    chat_id: str,
    text: str,
    household=None,
    user=None,
    assistant_runner=None,
) -> dict:
    if channel not in VALID_CHANNELS:
        raise ValueError(f'Canal inválido: {channel}')

    clean_chat_id = str(chat_id).strip()
    if not clean_chat_id:
        raise ValueError('Identificador de conversa obrigatório.')

    clean_text = (text or '').strip()

    if household is None and user is None:
        household, user = resolve_default_household_and_user()
    elif household is not None and user is None:
        membership = (
            HouseholdMembership.objects.select_related('user')
            .filter(household=household, is_active=True, user__is_active=True)
            .order_by('pk')
            .first()
        )
        if membership is None:
            raise ChannelConfigurationError('Nenhum membro ativo encontrado no lar informado.')
        user = membership.user
    elif household is None and user is not None:
        membership = (
            HouseholdMembership.objects.select_related('household')
            .filter(user=user, is_active=True, household__is_active=True)
            .order_by('pk')
            .first()
        )
        if membership is None:
            raise ChannelConfigurationError('Nenhum lar ativo encontrado para o usuário informado.')
        household = membership.household

    state, _ = ChannelConversationState.objects.get_or_create(
        household=household,
        channel=channel,
        external_chat_id=clean_chat_id,
        defaults={'history': []},
    )

    if _is_reset_command(clean_text):
        state.history = []
        state.save(update_fields=['history', 'updated_at'])
        reset_answer = 'Histórico da conversa limpo. Pode mandar sua próxima pergunta ou lançamento.'
        reset_result = {
            'answer': reset_answer,
            'mode': 'command',
            'model': 'system',
            'sources': [],
            'actions': [],
            'tools_used': [],
        }
        return {'reply': reset_answer, 'result': reset_result}

    runner = assistant_runner
    if runner is None:
        from ai.assistant import run_assistant_turn

        runner = run_assistant_turn

    prior_history = _sanitize_history(state.history)[-MAX_HISTORY_MESSAGES:]
    result = runner(
        household=household,
        user=user,
        message=clean_text,
        history=prior_history,
        month_key=None,
    )
    reply = format_channel_reply(result)

    model_history_text = _sanitize_text(str((result or {}).get('answer') or reply))
    updated_history = _sanitize_history(
        prior_history
        + [
            {'role': 'user', 'text': clean_text[:MAX_HISTORY_ENTRY_CHARS]},
            {'role': 'model', 'text': model_history_text[:MAX_HISTORY_ENTRY_CHARS]},
        ]
    )
    state.history = updated_history
    state.save(update_fields=['history', 'updated_at'])

    return {'reply': reply, 'result': result}
