"""Smart credit-card charge categorization for Lar Finance.

Layered resolution order (highest priority first):
1. Manual charge override (`category_source='manual'`) — never overwritten by sync.
2. Household-learned `CardCategoryRule` (`source='manual'` before `source='ai'`,
   longest `match_pattern` wins).
3. Deterministic Brazilian merchant rules (`MERCHANT_RULES`) — fixes common Pluggy
   misclassifications like `MERCADOLIVRE*` -> `Investments` or `ANTHROPIC` -> `Transfers`.
4. Pluggy EN -> PT-BR category map (`PLUGGY_CATEGORY_MAP`).
5. Optional Gemini batch classification for merchants still falling into `Outros`.
"""

import json
import logging
import os
import re
import unicodedata
import urllib.error
import urllib.request

from django.db import transaction as db_transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

GEMINI_API_BASE = 'https://generativelanguage.googleapis.com/v1beta'
DEFAULT_PRIMARY_MODEL = 'gemini-2.5-flash'
DEFAULT_FALLBACK_MODEL = 'gemini-2.0-flash'
HTTP_TIMEOUT_SECONDS = 20
MAX_AI_MERCHANTS_BATCH = 60

CANONICAL_CATEGORIES = (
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
)

CANONICAL_CATEGORIES_SET = frozenset(CANONICAL_CATEGORIES)

_GEO_SUFFIX_RE = re.compile(
    r'\b(?:'
    r'san francisco ca|munchen deu|rio de janeiro|belo horizonte|'
    r'vila velha|sao paulo|santa teresa|linhares|cariacica|vitoria|'
    r'osasco|sapiranga|recife|curitiba|serra|bra|deu|usa'
    r')\b'
)

_ACQUIRER_PREFIX_RE = re.compile(r'^(?:mp|pag|pagseguro|ec|dl|hbl|zp)\s+')

# Order matters! More specific / error-prone rules MUST precede broad keywords
# (e.g., `Compras Online` with `mercadolivre` precedes `Mercado` with `mercado `).
MERCHANT_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        'Juros, IOF e Taxas',
        (
            'iof',
            'juros de mora',
            'juros do rotativo',
            'juros por atraso',
            'juros rotativo',
            'multa por atraso',
            'encargos refinanciamento',
            'encargos',
            'refinanciamento',
            'anuidade',
            'seguroemprestimo',
            'seguro emprestimo',
            'tarifa',
        ),
    ),
    (
        'Trabalho, IA e Tech',
        (
            'stripe z ai',
            'stripe-z.ai',
            'anomaly',
            'opencode',
            'anthropic',
            'claude',
            'openai',
            'chatgpt',
            'cursor',
            'contabo',
            'hostinger',
            'google ads',
            'google cloud',
            'zoho',
            'kabum',
            'infopel',
            'coimbra computadores',
            'github',
            'vercel',
            'cloudflare',
            'digitalocean',
            'microsoft',
            'adobe',
            'canva',
            'notion',
            'figma',
        ),
    ),
    (
        'Assinaturas e Telecom',
        (
            'dl google',
            'google one',
            'vivo easy',
            'claro tv',
            'apple com',
            'icloud',
            'netflix',
            'spotify',
            'youtube',
            'amazon prime',
            'prime video',
            'disney',
            'hbo',
            'globoplay',
            'ifood club',
            'vivo',
            'claro',
            'tim ',
            'starlink',
        ),
    ),
    (
        'Academia e Bem-estar',
        (
            'allpfit',
            'smart fit',
            'smartfit',
            'bluefit',
            'academia',
            'crossfit',
            'pilates',
            'wellhub',
            'gympass',
            'totalpass',
        ),
    ),
    (
        'Pet',
        (
            'pet gloria',
            'petz',
            'cobasi',
            'petlove',
            'magicdog',
            'pet shop',
            'petshop',
            'veterinar',
            'racao',
        ),
    ),
    (
        'Educação',
        (
            'hubla',
            'pycode',
            'hotmart',
            'kiwify',
            'udemy',
            'alura',
            'rocketseat',
            'coursera',
            'escola',
            'colegio',
            'faculdade',
            'livraria',
            'kindle',
        ),
    ),
    (
        'Casa e Utilidades',
        (
            'dufrio',
            'hd home',
            'arlindo broedel',
            'prolar',
            'eletrocasa',
            'multcopias',
            'leroy merlin',
            'glomacol',
            'kalunga',
            'papelaria',
            'camicado',
            'tok stok',
            'madeiramadeira',
            'telhanorte',
            'construcao',
            'ferragens',
            'moveis',
        ),
    ),
    (
        'Vestuário e Beleza',
        (
            'usefe',
            'usef',
            'constance',
            'losneto',
            'balaozinho',
            'riachuelo',
            'renner',
            'zara',
            'hering',
            'centauro',
            'netshoes',
            'nike',
            'adidas',
            'puma',
            'arezzo',
            'studio 08',
            'barbearia',
            'salao',
            'boticario',
            'natura',
            'sephora',
            'marisa',
            'pernambucanas',
            'zury',
        ),
    ),
    (
        'Saúde e Farmácia',
        (
            'farmacia',
            'drogaria',
            'drogasil',
            'droga raia',
            'drogaraia',
            'pacheco',
            'indiana',
            'pague menos',
            'paguemenos',
            'panvel',
            'ultrafarma',
            'laboratorio',
            'clinica',
            'hospital',
            'odonto',
            'dentista',
            'otica',
        ),
    ),
    (
        'Restaurantes e Delivery',
        (
            'fernandolanch',
            'quiosque alto astr',
            'sky lanches',
            'ifood',
            'ifd ',
            'rappi',
            'ubereats',
            'churrascaria',
            'restaurante',
            'lanchonete',
            'pizzaria',
            'hamburguer',
            'burger',
            'mcdonald',
            'bobs',
            'bob s',
            'bacio di latte',
            'sorvet',
            'acai',
            'padaria',
            'confeitaria',
            'pastelaria',
            'cafeteria',
            'starbucks',
            'cacau show',
            'outback',
            'madero',
            'subway',
        ),
    ),
    (
        'Compras Online',
        (
            'mercadolivre',
            'mercado livre',
            'shopee',
            'amazon',
            'aliexpress',
            'shein',
            'magalu',
            'magazine luiza',
            'americanas',
            'casas bahia',
            'temu',
            'kalinski',
        ),
    ),
    (
        'Mercado',
        (
            'hunger comercio',
            'distribuidorado',
            'distribuidora',
            'provincia do pao',
            'supermercado',
            'hipermercado',
            'atacadao',
            'assai',
            'carrefour',
            'extrabom',
            'perim',
            'carone',
            'fiorese',
            'casagrande',
            'hortifruti',
            'sacolao',
            'acougue',
            'emporio',
            'mercearia',
            'mercado ',
        ),
    ),
    (
        'Transporte e Carro',
        (
            'uber',
            '99pop',
            '99app',
            'posto ',
            'ipiranga',
            'shell',
            'br mania',
            'petrobras',
            'combustivel',
            'estacionamento',
            'estapar',
            'sem parar',
            'semparar',
            'veloe',
            'conectcar',
            'pedagio',
            'oficina',
            'autopecas',
            'pneu',
            'detran',
            'multa',
        ),
    ),
    (
        'Lazer e Viagem',
        (
            'cinema',
            'cinemark',
            'kinoplex',
            'ingresso',
            'sympla',
            'eventim',
            'eventos',
            'hotel',
            'pousada',
            'airbnb',
            'booking',
            'latam',
            'azul linhas',
            'gol linhas',
            'decolar',
            'localiza',
            'movida',
        ),
    ),
    (
        'Pix e Transferências',
        (
            'pix cred',
            'pix ',
            'ajuste a debito',
            'ajuste a credito',
            'transferencia',
        ),
    ),
)

_LEGACY_CATEGORIES = {
    'Assinaturas e Tech': 'Trabalho, IA e Tech',
    'Vestuário e Estilo': 'Vestuário e Beleza',
}

PLUGGY_CATEGORY_MAP: dict[str, str] = {
    'groceries': 'Mercado',
    'supermarkets': 'Mercado',
    'eating out': 'Restaurantes e Delivery',
    'restaurants': 'Restaurantes e Delivery',
    'food delivery': 'Restaurantes e Delivery',
    'food and drink': 'Restaurantes e Delivery',
    'coffee': 'Restaurantes e Delivery',
    'bars': 'Restaurantes e Delivery',
    'bakery': 'Restaurantes e Delivery',
    'digital services': 'Trabalho, IA e Tech',
    'electronics': 'Trabalho, IA e Tech',
    'telecommunications': 'Assinaturas e Telecom',
    'subscriptions': 'Assinaturas e Telecom',
    'software': 'Trabalho, IA e Tech',
    'internet': 'Assinaturas e Telecom',
    'online shopping': 'Compras Online',
    'shopping': 'Compras Online',
    'clothing': 'Vestuário e Beleza',
    'apparel': 'Vestuário e Beleza',
    'sports goods': 'Vestuário e Beleza',
    'beauty': 'Vestuário e Beleza',
    'personal care': 'Vestuário e Beleza',
    'pharmacy': 'Saúde e Farmácia',
    'healthcare': 'Saúde e Farmácia',
    'health': 'Saúde e Farmácia',
    'medical': 'Saúde e Farmácia',
    'gas stations': 'Transporte e Carro',
    'tolls and in vehicle payment': 'Transporte e Carro',
    'taxi and ride-hailing': 'Transporte e Carro',
    'parking': 'Transporte e Carro',
    'traffic tickets': 'Transporte e Carro',
    'automotive': 'Transporte e Carro',
    'vehicle maintenance': 'Transporte e Carro',
    'transportation': 'Transporte e Carro',
    'transport': 'Transporte e Carro',
    'houseware': 'Casa e Utilidades',
    'office supplies': 'Casa e Utilidades',
    'home': 'Casa e Utilidades',
    'furniture': 'Casa e Utilidades',
    'wellness and fitness': 'Academia e Bem-estar',
    'fitness': 'Academia e Bem-estar',
    'gym': 'Academia e Bem-estar',
    'school': 'Educação',
    'education': 'Educação',
    'books': 'Educação',
    'pet supplies and vet': 'Pet',
    'pets': 'Pet',
    'cinema, theater and concerts': 'Lazer e Viagem',
    'entertainment': 'Lazer e Viagem',
    'tickets': 'Lazer e Viagem',
    'accomodation': 'Lazer e Viagem',  # Pluggy typo
    'accommodation': 'Lazer e Viagem',
    'travel': 'Lazer e Viagem',
    'airlines': 'Lazer e Viagem',
    'tax on financial operations': 'Juros, IOF e Taxas',
    'interests charged': 'Juros, IOF e Taxas',
    'late payment and overdraft costs': 'Juros, IOF e Taxas',
    'bank fees': 'Juros, IOF e Taxas',
    'taxes': 'Juros, IOF e Taxas',
    'fees': 'Juros, IOF e Taxas',
    'insurance': 'Juros, IOF e Taxas',
    'transfers': 'Pix e Transferências',
    'transfer - pix': 'Pix e Transferências',
    'pix': 'Pix e Transferências',
    'same person transfer': 'Pix e Transferências',
    'income': 'Outros',
    'services': 'Outros',
    'investments': 'Outros',
    'recorrente prevista': 'Outros',
    'compra prevista': 'Outros',
    'outros': 'Outros',
    'other': 'Outros',
    'others': 'Outros',
}


def normalize_merchant_text(text: str | None) -> str:
    """Lowercase ASCII text with installments stripped and punctuation collapsed."""
    raw = (
        unicodedata.normalize('NFKD', text or '')
        .encode('ascii', 'ignore')
        .decode('ascii')
        .lower()
    )
    raw = re.sub(r'\b\d+/\d+\b', '', raw)
    raw = re.sub(r'[^a-z0-9]+', ' ', raw)
    return re.sub(r'\s+', ' ', raw).strip()[:120]


def extract_merchant_pattern(description: str | None) -> str:
    """Extract a stable merchant key suitable for household learning rules."""
    base = normalize_merchant_text(description)
    if not base:
        return ''
    cleaned = _GEO_SUFFIX_RE.sub(' ', base)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    cleaned = _ACQUIRER_PREFIX_RE.sub('', cleaned).strip()
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()[:120]
    return cleaned if len(cleaned) >= 3 else base


def match_merchant_rule(description: str | None) -> str | None:
    """Return canonical category from deterministic Brazilian merchant rules."""
    norm = normalize_merchant_text(description)
    if not norm:
        return None
    padded = f' {norm} '
    for category, keywords in MERCHANT_RULES:
        for kw in keywords:
            # TIM is a word, not the suffix of Eventim.
            if (f' {kw}' if kw == 'tim ' else kw) in padded:
                return category
    return None


def category_pattern_matches(pattern: str, normalized_description: str) -> bool:
    """Use the same matching criteria for sync, rule counts and rule edits."""
    return (
        len(pattern) >= 3
        and bool(normalized_description)
        and (pattern in normalized_description or normalized_description in pattern)
    )


def _match_household_rule(norm_desc: str, household_rules) -> object | None:
    if not household_rules or not norm_desc:
        return None
    matches = []
    for rule in household_rules:
        pat = getattr(rule, 'match_pattern', '') or ''
        if category_pattern_matches(pat, norm_desc):
            prio = 1 if getattr(rule, 'source', 'manual') == 'manual' else 0
            matches.append((prio, len(pat), rule))
    if not matches:
        return None
    matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return matches[0][2]


def resolve_charge_category(
    description: str | None,
    raw_category: str | None = '',
    household_rules=None,
) -> tuple[str, str]:
    """Resolve `(category, source)` using layered priority rules."""
    norm_desc = normalize_merchant_text(description)
    matched_rule = _match_household_rule(norm_desc, household_rules)
    if matched_rule is not None:
        source = 'ai' if getattr(matched_rule, 'source', 'manual') == 'ai' else 'rule'
        category = matched_rule.category
        return _LEGACY_CATEGORIES.get(category, category), source

    merchant_cat = match_merchant_rule(description)
    if merchant_cat:
        return merchant_cat, 'auto'

    raw_clean = (raw_category or '').strip()
    if raw_clean:
        mapped = PLUGGY_CATEGORY_MAP.get(raw_clean.lower())
        if mapped is not None:
            return mapped, 'auto'
        raw_clean = _LEGACY_CATEGORIES.get(raw_clean, raw_clean)
        if raw_clean in CANONICAL_CATEGORIES_SET:
            return raw_clean, 'auto'

    return 'Outros', 'auto'


def _call_gemini_json(prompt: str, api_key: str, model: str) -> dict | None:
    url = f'{GEMINI_API_BASE}/models/{model}:generateContent?key={api_key}'
    payload = {
        'contents': [{'role': 'user', 'parts': [{'text': prompt}]}],
        'generationConfig': {
            'temperature': 0.1,
            'responseMimeType': 'application/json',
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        body = json.loads(resp.read().decode('utf-8'))
    candidates = body.get('candidates') or []
    if not candidates:
        return None
    parts = (candidates[0].get('content') or {}).get('parts') or []
    text = ''.join(p.get('text', '') for p in parts if isinstance(p, dict)).strip()
    if not text:
        return None
    parsed = json.loads(text)
    return parsed if isinstance(parsed, dict) else None


def classify_merchants_with_gemini(merchants: list[dict]) -> dict[str, str]:
    """Batch-classify unknown merchants with Gemini into canonical PT-BR categories."""
    api_key = (os.environ.get('GEMINI_API_KEY') or '').strip()
    if not api_key or not merchants:
        return {}

    batch = merchants[:MAX_AI_MERCHANTS_BATCH]
    cats_text = ', '.join(CANONICAL_CATEGORIES)
    prompt = (
        'Você é um classificador financeiro brasileiro de faturas de cartão.\n'
        f'Categorias permitidas (use EXATAMENTE um destes nomes): {cats_text}.\n'
        'Classifique cada estabelecimento abaixo em JSON no formato '
        '{"<pattern>": "<categoria>"}. '
        'Use "Outros" somente quando realmente não for possível inferir.\n'
        f'Estabelecimentos:\n{json.dumps(batch, ensure_ascii=False)}'
    )
    models = (
        (os.environ.get('GEMINI_MODEL') or DEFAULT_PRIMARY_MODEL).strip(),
        (os.environ.get('GEMINI_FALLBACK_MODEL') or DEFAULT_FALLBACK_MODEL).strip(),
    )
    raw_result = None
    for model in dict.fromkeys(m for m in models if m):
        try:
            raw_result = _call_gemini_json(prompt, api_key, model)
            if raw_result:
                break
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
            logger.warning(
                'Gemini batch categorization failed for model %s: %s',
                model,
                exc.__class__.__name__,
            )

    if not raw_result:
        return {}

    allowed_patterns = {m['pattern'] for m in batch if m.get('pattern')}
    cleaned: dict[str, str] = {}
    for pattern, category in raw_result.items():
        if pattern not in allowed_patterns:
            continue
        if not isinstance(category, str):
            continue
        cat = category.strip()
        if cat in CANONICAL_CATEGORIES_SET and cat != 'Outros':
            cleaned[pattern] = cat
    return cleaned


def recategorize_household_charges(
    *,
    household,
    user=None,
    use_ai: bool = True,
) -> dict:
    """Re-apply rules, deterministic classification, and optional Gemini AI batching."""
    from planner.models import CardCategoryRule, CardStatementCharge

    rules = list(CardCategoryRule.objects.filter(household=household))
    charges = list(
        CardStatementCharge.objects.filter(household=household).exclude(
            category_source=CardStatementCharge.CATEGORY_SOURCE_MANUAL
        )
    )

    to_update = []
    rules_applied = 0
    unknown_by_pattern: dict[str, dict] = {}

    for ch in charges:
        hint = ch.raw_category or ch.category
        if not ch.raw_category and ch.category:
            ch.raw_category = ch.category
        new_cat, new_src = resolve_charge_category(
            ch.description,
            raw_category=hint,
            household_rules=rules,
        )
        if new_src == 'rule':
            rules_applied += 1
        if new_cat == 'Outros':
            pat = extract_merchant_pattern(ch.description)
            if len(pat) >= 3 and pat not in unknown_by_pattern:
                unknown_by_pattern[pat] = {
                    'pattern': pat,
                    'description': ch.description[:80],
                    'raw_category': hint[:60],
                }
        ch._pending_new_cat = new_cat
        ch._pending_new_src = new_src

    ai_rules_created = 0
    ai_used = False
    ai_map: dict[str, str] = {}
    if use_ai and unknown_by_pattern:
        ai_map = classify_merchants_with_gemini(list(unknown_by_pattern.values()))
        ai_used = bool(os.environ.get('GEMINI_API_KEY', '').strip())

    existing_patterns = {r.match_pattern: r for r in rules}

    with db_transaction.atomic():
        for pat, cat in ai_map.items():
            existing = existing_patterns.get(pat)
            if existing is not None and existing.source == CardCategoryRule.SOURCE_MANUAL:
                continue
            rule, created = CardCategoryRule.objects.update_or_create(
                household=household,
                match_pattern=pat,
                defaults={
                    'category': cat,
                    'source': CardCategoryRule.SOURCE_AI,
                    'created_by': user,
                },
            )
            existing_patterns[pat] = rule
            if created:
                ai_rules_created += 1

        remaining_other = 0
        for ch in charges:
            new_cat = ch._pending_new_cat
            new_src = ch._pending_new_src
            if new_cat == 'Outros' and ai_map:
                pat = extract_merchant_pattern(ch.description)
                if pat in ai_map:
                    new_cat = ai_map[pat]
                    new_src = CardStatementCharge.CATEGORY_SOURCE_AI
            if new_cat == 'Outros':
                remaining_other += 1
            if (
                ch.category != new_cat
                or ch.category_source != new_src
                or (not ch.raw_category and new_cat != ch.category)
            ):
                ch.category = new_cat
                ch.category_source = new_src
                to_update.append(ch)

        if to_update:
            manual_now_ids = set(
                CardStatementCharge.objects.filter(
                    household=household,
                    pk__in=[ch.pk for ch in to_update],
                    category_source=CardStatementCharge.CATEGORY_SOURCE_MANUAL,
                ).values_list('pk', flat=True)
            )
            safe_updates = [ch for ch in to_update if ch.pk not in manual_now_ids]
            if safe_updates:
                CardStatementCharge.objects.bulk_update(
                    safe_updates,
                    ['category', 'category_source', 'raw_category'],
                    batch_size=500,
                )
            to_update = safe_updates

    return {
        'updated_count': len(to_update),
        'rules_applied': rules_applied,
        'ai_rules_created': ai_rules_created,
        'ai_used': ai_used,
        'remaining_other_count': remaining_other,
    }


def apply_category_rules_to_charges(*, household, patterns, category, exclude_ids=()):
    """Propagate edited rules once per matching charge, preserving manual overrides
    and more specific household rules (longest/manual rule wins)."""
    from planner.models import CardCategoryRule, CardStatementCharge

    household_rules = list(CardCategoryRule.objects.filter(household=household))
    candidates = (
        CardStatementCharge.objects.filter(household=household)
        .exclude(category_source=CardStatementCharge.CATEGORY_SOURCE_MANUAL)
        .exclude(pk__in=exclude_ids)
    )
    updates = []
    for charge in candidates.only('description', 'category', 'category_source', 'raw_category').iterator():
        normalized = normalize_merchant_text(charge.description)
        if not any(category_pattern_matches(pattern, normalized) for pattern in patterns):
            continue
        resolved_cat, resolved_src = resolve_charge_category(
            charge.description,
            raw_category=charge.raw_category or charge.category,
            household_rules=household_rules,
        )
        if charge.category != resolved_cat or charge.category_source != resolved_src:
            charge.raw_category = charge.raw_category or charge.category
            charge.category = resolved_cat
            charge.category_source = resolved_src
            updates.append(charge)
    return candidates.bulk_update(
        updates, ['category', 'category_source', 'raw_category'], batch_size=500
    )


@db_transaction.atomic
def apply_manual_charge_category(
    *,
    household,
    user,
    charge,
    category: str,
    apply_to_merchant: bool = True,
    additional_charges=(),
) -> dict:
    """Save one manual example per learned merchant or each selection individually."""
    from planner.models import CardCategoryRule, CardStatementCharge

    clean_cat = (category or '').strip()[:80]
    if not clean_cat:
        raise ValueError('Informe uma categoria válida.')

    selected = {ch.pk: ch for ch in (charge, *additional_charges)}
    patterns = set()
    now = timezone.now()
    for ch in selected.values():
        if ch.household_id != household.pk:
            raise ValueError('Compra de outro Lar.')
        pattern = extract_merchant_pattern(ch.description)
        learn = apply_to_merchant and len(pattern) >= 3
        if learn and pattern in patterns and ch.category_source != 'manual':
            ch.category_source = CardStatementCharge.CATEGORY_SOURCE_RULE
        else:
            ch.category_source = CardStatementCharge.CATEGORY_SOURCE_MANUAL
        if learn:
            patterns.add(pattern)
        ch.raw_category = ch.raw_category or ch.category
        ch.category = clean_cat
        ch.updated_at = now

    updated_count = CardStatementCharge.objects.filter(household=household).bulk_update(
        selected.values(),
        ['category', 'category_source', 'raw_category', 'updated_at'],
        batch_size=500,
    )
    for pattern in sorted(patterns):
        CardCategoryRule.objects.update_or_create(
            household=household,
            match_pattern=pattern,
            defaults={
                'category': clean_cat,
                'source': CardCategoryRule.SOURCE_MANUAL,
                'created_by': user,
            },
        )
    if patterns:
        updated_count += apply_category_rules_to_charges(
            household=household,
            patterns=patterns,
            category=clean_cat,
            exclude_ids=selected,
        )

    return {
        'category': clean_cat,
        'pattern': extract_merchant_pattern(charge.description) or charge.description,
        'updated_count': updated_count,
        'rule_saved': bool(patterns),
    }
