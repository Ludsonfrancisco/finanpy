"""Embedded AI Assistant orchestrator with Gemini Function Calling and SQLite fallback.

Uses Python stdlib `urllib.request` to call Google AI Studio REST API with zero
extra pip dependencies:
1. Primary model: `GEMINI_MODEL` (default `gemini-2.5-flash`)
2. Fallback model: `GEMINI_FALLBACK_MODEL` (default `gemini-2.0-flash`)
3. Local fallback: direct SQLite query via `ToolExecutor` (`mode='local_fallback'`)
"""

import json
import logging
import os
import re
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

from django.utils import timezone

from ai.tools import TOOL_DECLARATIONS, ToolExecutor, normalize_text
from households.models import FinancialOwner
from planner.categorization import CANONICAL_CATEGORIES
from planner.models import MonthlyPlanItem
from planner.services import get_default_active_month, parse_month_param

logger = logging.getLogger(__name__)

GEMINI_API_BASE = 'https://generativelanguage.googleapis.com/v1beta'
DEFAULT_PRIMARY_MODEL = 'gemini-2.5-flash'
DEFAULT_FALLBACK_MODEL = 'gemini-2.0-flash'
MAX_ROUNDS = 4
MAX_TOOL_CALLS = 14
MAX_HISTORY_MESSAGES = 6
HTTP_TIMEOUT_SECONDS = 25
SAO_PAULO_TZ = ZoneInfo('America/Sao_Paulo')

_CARD_OR_PROJECTION_KEYWORDS = (
    'cartao',
    'cartoes',
    'fatura',
    'faturas',
    'projecao',
    'projetar',
    'virada',
    'futuro',
    'proximos meses',
    'parcela',
    'parcelas',
    'emprestimo',
    'emprestimos',
    'divida',
    'dividas',
)

_WRITE_INTENT_KEYWORDS = (
    'criar',
    'crie',
    'lancar',
    'lance',
    'adicionar',
    'adicione',
    'marcar',
    'marque',
    'pagar',
    'paguei',
    'atualizar',
    'atualize',
    'alterar',
    'altere',
)

_PTBR_STOPWORDS = frozenset(
    {
        'a',
        'ao',
        'aos',
        'as',
        'com',
        'como',
        'conta',
        'contas',
        'da',
        'das',
        'de',
        'do',
        'dos',
        'e',
        'em',
        'esta',
        'estao',
        'este',
        'eu',
        'falta',
        'faltam',
        'fatura',
        'faturas',
        'gasto',
        'gastos',
        'hoje',
        'item',
        'itens',
        'janeiro',
        'fevereiro',
        'marco',
        'abril',
        'maio',
        'junho',
        'julho',
        'agosto',
        'setembro',
        'outubro',
        'novembro',
        'dezembro',
        'lar',
        'me',
        'mes',
        'meses',
        'meu',
        'meus',
        'minha',
        'minhas',
        'na',
        'nas',
        'no',
        'nos',
        'o',
        'os',
        'ou',
        'pago',
        'pagos',
        'para',
        'plano',
        'por',
        'projecao',
        'quais',
        'qual',
        'quanto',
        'quantos',
        'que',
        'resumo',
        'saldo',
        'sao',
        'se',
        'sem',
        'sobre',
        'tem',
        'tenho',
        'total',
        'um',
        'uma',
        'valor',
        'valores',
        'ver',
    }
)


def _default_http_requester(url: str, payload: dict, headers: dict) -> dict:
    body = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(
        url=url,
        data=body,
        headers=headers,
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as response:
        raw = response.read().decode('utf-8')
    return json.loads(raw)


def _build_system_instruction(*, household, focused_month_key: str) -> str:
    now_sp = timezone.now().astimezone(SAO_PAULO_TZ)
    owners = list(
        FinancialOwner.objects.filter(household=household, is_active=True).order_by('id')
    )
    owners_text = (
        ', '.join(f'{o.name} ({o.type})' for o in owners)
        if owners
        else 'Conjunto (shared)'
    )
    debt_types_text = ', '.join(
        f'{code}={label}' for code, label in MonthlyPlanItem.DEBT_TYPE_CHOICES
    )
    categories_text = ', '.join(CANONICAL_CATEGORIES)

    return (
        'Você é o assistente financeiro embarcado do Lar Finance.\n'
        f'Data e hora atuais (America/Sao_Paulo): {now_sp:%Y-%m-%d %H:%M}.\n'
        f'Mês em foco na tela: {focused_month_key}.\n'
        f'Lar atual: {household.name}.\n'
        f'Titulares ativos deste Lar: {owners_text}.\n'
        f'Tipos válidos de debt_type: {debt_types_text}.\n'
        f'As 16 categorias oficiais de compras no cartão: {categories_text}.\n\n'
        'CAPACIDADES:\n'
        '- Consultar saldos reais em dinheiro nas contas correntes e poupanças (`get_bank_balances`), '
        'resumo do mês, projeção, cartões, limites de crédito (casal, Eu, Esposa '
        'e por cartão com melhor dia de compra), status Open Finance e faturas filtradas por '
        'titular ou categoria.\n'
        '- Consultar categorias e estabelecimentos pendentes de triagem (`get_categories_and_pending`), '
        'sugerir categorias oficiais, aplicar categorizações e criar regras permanentes '
        '(`categorize_merchant`), ou rodar a organização inteligente (`run_smart_categorization`).\n'
        '- Listar, cadastrar (BRL/USD), pausar, reativar ou dispensar 1 mês de assinaturas e '
        'compras previstas nos cartões.\n'
        '- Criar, atualizar valor, marcar pago/em aberto e arquivar itens de forma reversível.\n\n'
        'REGRAS OBRIGATÓRIAS:\n'
        '1. Responda sempre em português do Brasil (pt-BR), de forma clara, direta e concisa.\n'
        '2. Nunca invente valores monetários, datas, dias de vencimento, parcelas ou categorias '
        'que o usuário não informou. Se faltar algum dado obrigatório, pergunte antes de agir.\n'
        '3. Antes de criar um novo item no plano (`create_plan_item`), consulte os itens existentes '
        '(`search_plan_items`) para evitar duplicidades.\n'
        '4. Quando o usuário pedir SUGESTÃO de categorização, consulte `get_categories_and_pending`, '
        'apresente sua sugestão para cada estabelecimento pendente e aguarde confirmação antes de '
        'gravar. Quando ele confirmar (ex.: "pode aplicar", "coloca como X"), chame '
        '`categorize_merchant` para cada estabelecimento confirmado.\n'
        '5. Nunca exclua registros permanentemente. Apenas execute ações seguras e reversíveis '
        'pelas ferramentas disponíveis.\n'
        '6. Baseie todos os números reais nas ferramentas consultadas e formate dinheiro em '
        'reais no padrão brasileiro (ex: R$ 1.234,56).'
    )


def _sanitize_history(history: list[dict] | None) -> list[dict]:
    if not isinstance(history, list):
        return []
    sanitized: list[dict] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        raw_role = str(item.get('role') or '').strip().lower()
        if raw_role == 'user':
            role = 'user'
        elif raw_role in {'model', 'assistant'}:
            role = 'model'
        else:
            continue

        text = item.get('text')
        if text is None:
            text = item.get('content')
        if not isinstance(text, str):
            continue
        clean_text = text.strip()
        if not clean_text:
            continue
        sanitized.append({'role': role, 'parts': [{'text': clean_text[:2000]}]})

    return sanitized[-MAX_HISTORY_MESSAGES:]


def _extract_answer_text(parts: list) -> str:
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get('thought') is True:
            continue
        text = part.get('text')
        if isinstance(text, str) and text.strip():
            chunks.append(text.strip())
    return '\n\n'.join(chunks).strip()


def _extract_function_calls(parts: list) -> list[dict]:
    calls: list[dict] = []
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get('functionCall'), dict):
            calls.append(part['functionCall'])
    return calls


def _call_model_with_fallback(
    *,
    models_to_try: list[str],
    payload: dict,
    api_key: str,
    http_requester,
) -> tuple[str, dict]:
    headers = {
        'Content-Type': 'application/json',
        'x-goog-api-key': api_key,
    }
    last_exc: Exception | None = None
    for model_name in models_to_try:
        url = f'{GEMINI_API_BASE}/models/{model_name}:generateContent'
        try:
            response = http_requester(url, payload, headers)
            if not isinstance(response, dict):
                raise ValueError('Resposta inválida da API Gemini.')
            return model_name, response
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            OSError,
            ValueError,
            RuntimeError,
        ) as exc:
            last_exc = exc
            logger.warning(
                'Gemini request failed for model %s (%s).',
                model_name,
                exc.__class__.__name__,
            )
    raise RuntimeError('Todos os modelos Gemini falharam.') from last_exc


def _extract_search_candidates(normalized_message: str) -> list[str]:
    tokens = re.findall(r'[a-z0-9]+', normalized_message)
    return [tok for tok in tokens if len(tok) >= 3 and tok not in _PTBR_STOPWORDS][:3]


def _run_local_fallback(
    *,
    household,
    user,
    message: str,
    focused_month,
    focused_month_key: str,
) -> dict:
    executor = ToolExecutor(household=household, user=user, default_month=focused_month)
    norm_msg = normalize_text(message)

    summary = executor.execute('get_month_summary', {'month': focused_month_key})

    wants_cards_or_proj = any(kw in norm_msg for kw in _CARD_OR_PROJECTION_KEYWORDS)
    cards_data = None
    if wants_cards_or_proj:
        cards_data = executor.execute(
            'get_cards_and_projection',
            {'month': focused_month_key, 'months_count': 6},
        )

    matched_items: list[dict] = []
    search_terms = _extract_search_candidates(norm_msg)
    for term in search_terms:
        search_res = executor.execute(
            'search_plan_items',
            {'query': term, 'month': focused_month_key},
        )
        if search_res.get('items'):
            matched_items = search_res['items']
            break

    if not matched_items:
        all_res = executor.execute('search_plan_items', {'month': focused_month_key})
        matched_items = all_res.get('items', [])

    lines: list[str] = [
        f"Resumo local de {summary['month_label']} ({summary['month']}):",
        f"- Entradas: R$ {summary['income_total_fmt']}",
        f"- Saídas: R$ {summary['expenses_total_fmt']}",
        (
            f"- Pago: R$ {summary['paid_total_fmt']} ({summary['paid_pct']}%) | "
            f"Em aberto: R$ {summary['remaining_total_fmt']} ({summary['open_count']} itens)"
        ),
        f"- Saldo previsto: R$ {summary['surplus_fmt']}",
    ]

    if summary.get('breakdown'):
        top_parts = ', '.join(
            f"{b['label']}: R$ {b['total_fmt']} ({b['pct']}%)"
            for b in summary['breakdown'][:3]
        )
        lines.append(f'- Principais grupos: {top_parts}.')

    if cards_data is not None:
        lines.append(
            f"- Cartões no mês: R$ {cards_data['cards_current_total_fmt']} "
            f"(próximos meses: R$ {cards_data['cards_future_total_fmt']})."
        )
        turnaround = cards_data.get('turnaround_month')
        if turnaround:
            lines.append(
                f"- Virada prevista na projeção: {turnaround['label']} "
                f"({turnaround['month']}) com saldo de R$ {turnaround['surplus_fmt']}."
            )

    wants_limits = any(kw in norm_msg for kw in ('limite', 'limites', 'disponivel'))
    limits_data = (
        executor.execute('get_credit_limits', {'month': focused_month_key})
        if wants_limits
        else None
    )

    wants_categories = any(
        kw in norm_msg for kw in ('categoria', 'categorias', 'pendente', 'pendentes', 'triagem')
    )
    categories_data = (
        executor.execute('get_categories_and_pending', {'month': focused_month_key})
        if wants_categories
        else None
    )

    wants_bank_cash = any(
        kw in norm_msg
        for kw in (
            'em conta',
            'na conta',
            'dinheiro',
            'saldos',
            'banco',
            'corrente',
            'poupanca',
        )
    )
    bank_data = (
        executor.execute('get_bank_balances', {})
        if wants_bank_cash
        else None
    )

    if bank_data is not None:
        if bank_data.get('has_synced_balance'):
            acc_preview = '; '.join(
                f"{a['bank_name']} ({a['subtype_label']}): R$ {a['balance_fmt']}"
                for a in bank_data.get('accounts', [])[:6]
                if a.get('balance_fmt') is not None
            )
            lines.append(
                f"- Saldo em conta: R$ {bank_data['total_balance_fmt']}"
                + (f" ({acc_preview})." if acc_preview else '.')
            )
        else:
            lines.append(
                '- Saldo em conta: ainda não sincronizado. Clique em "Saldos" → "Atualizar saldos" no topo.'
            )

    if limits_data is not None and limits_data['total']['has_limit']:
        lines.append(
            f"- Limite livre (casal): R$ {limits_data['total']['free_after_forecast_fmt']} "
            f"de R$ {limits_data['total']['credit_limit_fmt']} "
            f"({limits_data['total']['utilization_pct']}% em uso)."
        )

    if categories_data is not None:
        lines.append(
            f"- Categorias: {categories_data['categorized_pct']}% organizadas "
            f"({categories_data['pending_groups_count']} estabelecimento(s) pendente(s), "
            f"{categories_data['pending_charges_count']} compra(s))."
        )

    if matched_items:
        open_items = [it for it in matched_items if not it.get('is_paid')]
        preview = open_items[:5] if open_items else matched_items[:5]
        preview_label = 'Itens em aberto' if open_items else 'Itens encontrados'
        formatted_items = '; '.join(
            f"{it['name']} (R$ {it['amount_fmt']})" for it in preview
        )
        lines.append(f'- {preview_label}: {formatted_items}.')

    if any(kw in norm_msg for kw in _WRITE_INTENT_KEYWORDS):
        lines.append(
            'Modo offline ativo (sem conexão com a IA): consultei os dados locais do Lar, '
            'mas lançamentos e alterações automáticas exigem a conexão Gemini ativa.'
        )

    return {
        'answer': '\n'.join(lines),
        'mode': 'local_fallback',
        'model': 'local-db',
        'sources': executor.sources,
        'actions': [],
        'tools_used': executor.tools_used,
    }


def _synthesize_action_summary(executor: ToolExecutor) -> str:
    if executor.actions:
        labels = '; '.join(act['label'] for act in executor.actions)
        return f'Ações concluídas no plano: {labels}.'
    return 'Consulta concluída nos dados do Lar. Veja as referências abaixo.'


def run_assistant_turn(
    *,
    household,
    user,
    message: str,
    history: list[dict] | None = None,
    month_key: str | None = None,
    requester=None,
) -> dict:
    """Execute one assistant turn with Gemini Function Calling and local SQLite fallback."""
    clean_message = (message or '').strip()
    now_sp = timezone.now().astimezone(SAO_PAULO_TZ).date()
    focused_month = parse_month_param(
        month_key, fallback=get_default_active_month(household, today=now_sp)
    )
    focused_month_key = f'{focused_month:%Y-%m}'

    api_key = os.environ.get('GEMINI_API_KEY', '').strip()
    if not api_key:
        return _run_local_fallback(
            household=household,
            user=user,
            message=clean_message,
            focused_month=focused_month,
            focused_month_key=focused_month_key,
        )

    primary_model = os.environ.get('GEMINI_MODEL', '').strip() or DEFAULT_PRIMARY_MODEL
    fallback_model = os.environ.get('GEMINI_FALLBACK_MODEL', '').strip() or DEFAULT_FALLBACK_MODEL
    model_chain = [primary_model]
    if fallback_model != primary_model:
        model_chain.append(fallback_model)

    http_requester = requester or _default_http_requester
    executor = ToolExecutor(household=household, user=user, default_month=focused_month)

    system_instruction = _build_system_instruction(
        household=household,
        focused_month_key=focused_month_key,
    )
    contents = _sanitize_history(history)
    contents.append({'role': 'user', 'parts': [{'text': clean_message}]})

    active_model = primary_model
    total_tool_calls = 0

    try:
        for _round_idx in range(MAX_ROUNDS):
            payload = {
                'systemInstruction': {'parts': [{'text': system_instruction}]},
                'contents': contents,
                'tools': [{'functionDeclarations': TOOL_DECLARATIONS}],
                'generationConfig': {
                    'temperature': 0.2,
                },
            }

            if active_model == primary_model:
                models_to_try = model_chain
            else:
                models_to_try = [active_model]

            active_model, response_data = _call_model_with_fallback(
                models_to_try=models_to_try,
                payload=payload,
                api_key=api_key,
                http_requester=http_requester,
            )

            candidates = response_data.get('candidates') or []
            if not candidates:
                raise RuntimeError('Resposta Gemini sem candidates.')

            candidate = candidates[0] if isinstance(candidates[0], dict) else {}
            model_content = candidate.get('content') or {}
            raw_parts = model_content.get('parts') or []

            # CRITICAL GEMINI 2.5 REQUIREMENT:
            # Preserve candidate['content']['parts'] VERBATIM (including thoughtSignature,
            # thought, functionCall, etc.) when appending the model turn back into contents.
            contents.append(
                {
                    'role': model_content.get('role') or 'model',
                    'parts': raw_parts,
                }
            )

            function_calls = _extract_function_calls(raw_parts)
            if not function_calls:
                answer = _extract_answer_text(raw_parts) or _synthesize_action_summary(executor)
                return {
                    'answer': answer,
                    'mode': 'gemini',
                    'model': active_model,
                    'sources': executor.sources,
                    'actions': executor.actions,
                    'tools_used': executor.tools_used,
                }

            response_parts: list[dict] = []
            for call in function_calls:
                call_name = call.get('name', '')
                call_args = call.get('args') if isinstance(call.get('args'), dict) else {}
                if total_tool_calls >= MAX_TOOL_CALLS:
                    tool_result = {
                        'error': 'Limite de chamadas de ferramentas por mensagem atingido.'
                    }
                else:
                    total_tool_calls += 1
                    tool_result = executor.execute(call_name, call_args)

                response_parts.append(
                    {
                        'functionResponse': {
                            'name': call_name,
                            'response': {'result': tool_result},
                        }
                    }
                )

            contents.append({'role': 'user', 'parts': response_parts})

        return {
            'answer': _synthesize_action_summary(executor),
            'mode': 'gemini',
            'model': active_model,
            'sources': executor.sources,
            'actions': executor.actions,
            'tools_used': executor.tools_used,
        }
    except RuntimeError:
        return _run_local_fallback(
            household=household,
            user=user,
            message=clean_message,
            focused_month=focused_month,
            focused_month_key=focused_month_key,
        )
