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

logger = logging.getLogger(__name__)

GEMINI_API_BASE = 'https://generativelanguage.googleapis.com/v1beta'
DEFAULT_PRIMARY_MODEL = 'gemini-2.5-flash'
DEFAULT_FALLBACK_MODEL = 'gemini-2.0-flash'
HTTP_TIMEOUT_SECONDS = 20
MAX_AI_MERCHANTS_BATCH = 60

CANONICAL_CATEGORIES = (
    'Mercado',
    'Restaurantes e Delivery',
    'Assinaturas e Tech',
    'Compras Online',
    'Vestuário e Estilo',
    'Saúde e Farmácia',
    'Transporte e Carro',
    'Casa e Utilidades',
    'Academia e Bem-estar',
    'Educação',
    'Pet',
    'Lazer e Viagem',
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
        'Assinaturas e Tech',
        (
            'anthropic',
            'claude',
            'openai',
            'chatgpt',
            'cursor ai',
            'cursor,',
            'cursor powered',
            'opencode',
            'contabo',
            'google cloud',
            'dl google',
            'apple com bill',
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
            'github',
            'vercel',
            'cloudflare',
            'digitalocean',
            'microsoft',
            'adobe',
            'canva',
            'notion',
            'figma',
            'starlink',
            'vivo',
            'claro',
            'tim ',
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
            'kabum',
            'americanas',
            'casas bahia',
            'temu',
            'kalinski',
        ),
    ),
    (
        'Mercado',
        (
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
        'Vestuário e Estilo',
        (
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
        'Casa e Utilidades',
        (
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
    'digital services': 'Assinaturas e Tech',
    'electronics': 'Assinaturas e Tech',
    'telecommunications': 'Assinaturas e Tech',
    'subscriptions': 'Assinaturas e Tech',
    'software': 'Assinaturas e Tech',
    'internet': 'Assinaturas e Tech',
    'online shopping': 'Compras Online',
    'shopping': 'Compras Online',
    'clothing': 'Vestuário e Estilo',
    'apparel': 'Vestuário e Estilo',
    'sports goods': 'Vestuário e Estilo',
    'beauty': 'Vestuário e Estilo',
    'personal care': 'Vestuário e Estilo',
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
    padded = f'{norm} '
    for category, keywords in MERCHANT_RULES:
        for kw in keywords:
            if kw in padded:
                return category
    return None


def _match_household_rule(norm_desc: str, household_rules) -> object | None:
    if not household_rules or not norm_desc:
        return None
    matches = []
    for rule in household_rules:
        pat = getattr(rule, 'match_pattern', '') or ''
        if len(pat) >= 3 and (pat in norm_desc or norm_desc in pat):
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
        return matched_rule.category, source

    merchant_cat = match_merchant_rule(description)
    if merchant_cat:
        return merchant_cat, 'auto'

    raw_clean = (raw_category or '').strip()
    if raw_clean:
        mapped = PLUGGY_CATEGORY_MAP.get(raw_clean.lower())
        if mapped is not None:
            return mapped, 'auto'
        return raw_clean[:80], 'auto'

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
            CardStatementCharge.objects.bulk_update(
                to_update,
                ['category', 'category_source', 'raw_category'],
                batch_size=500,
            )

    return {
        'updated_count': len(to_update),
        'rules_applied': rules_applied,
        'ai_rules_created': ai_rules_created,
        'ai_used': ai_used,
        'remaining_other_count': remaining_other,
    }


def apply_manual_charge_category(
    *,
    household,
    user,
    charge,
    category: str,
    apply_to_merchant: bool = True,
) -> dict:
    """Save manual override on a charge and optionally teach a household rule."""
    from planner.models import CardCategoryRule, CardStatementCharge

    clean_cat = (category or '').strip()[:80]
    if not clean_cat:
        raise ValueError('Informe uma categoria válida.')

    pattern = extract_merchant_pattern(charge.description)
    updated_count = 0
    rule_saved = False

    with db_transaction.atomic():
        if not charge.raw_category and charge.category:
            charge.raw_category = charge.category
        charge.category = clean_cat
        charge.category_source = CardStatementCharge.CATEGORY_SOURCE_MANUAL
        charge.save(update_fields=['category', 'category_source', 'raw_category', 'updated_at'])
        updated_count += 1

        if apply_to_merchant and len(pattern) >= 3:
            CardCategoryRule.objects.update_or_create(
                household=household,
                match_pattern=pattern,
                defaults={
                    'category': clean_cat,
                    'source': CardCategoryRule.SOURCE_MANUAL,
                    'created_by': user,
                },
            )
            rule_saved = True

            siblings = list(
                CardStatementCharge.objects.filter(household=household)
                .exclude(pk=charge.pk)
                .exclude(category_source=CardStatementCharge.CATEGORY_SOURCE_MANUAL)
            )
            sibling_updates = []
            for sib in siblings:
                norm_sib = normalize_merchant_text(sib.description)
                if pattern in norm_sib or norm_sib in pattern:
                    if not sib.raw_category and sib.category:
                        sib.raw_category = sib.category
                    sib.category = clean_cat
                    sib.category_source = CardStatementCharge.CATEGORY_SOURCE_RULE
                    sibling_updates.append(sib)
            if sibling_updates:
                CardStatementCharge.objects.bulk_update(
                    sibling_updates,
                    ['category', 'category_source', 'raw_category'],
                    batch_size=500,
                )
                updated_count += len(sibling_updates)

    return {
        'category': clean_cat,
        'pattern': pattern,
        'updated_count': updated_count,
        'rule_saved': rule_saved,
    }
