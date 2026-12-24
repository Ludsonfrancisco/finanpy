from collections import defaultdict

from django.db import migrations

BATCH_SIZE = 500

# Frozen 0010 classifications. Restoring just raw_category would bring back
# Pluggy labels (e.g. Investments) instead of the previous merchant categories.
PREVIOUS_MERCHANTS = (
    ('Juros, IOF e Taxas', (
        'iof', 'juros de mora', 'juros do rotativo', 'juros por atraso',
        'juros rotativo',
        'multa por atraso', 'encargos refinanciamento', 'encargos', 'refinanciamento',
        'anuidade', 'seguroemprestimo', 'seguro emprestimo', 'tarifa',
    )),
    ('Assinaturas e Tech', (
        'anthropic', 'claude', 'openai', 'chatgpt', 'cursor ai', 'cursor,',
        'cursor powered',
        'opencode', 'contabo', 'google cloud', 'dl google', 'apple com bill',
        'apple com',
        'icloud', 'netflix', 'spotify', 'youtube', 'amazon prime', 'prime video',
        'disney',
        'hbo', 'globoplay', 'github', 'vercel', 'cloudflare', 'digitalocean',
        'microsoft',
        'adobe', 'canva', 'notion', 'figma', 'starlink', 'vivo', 'claro', 'tim ',
    )),
    ('Academia e Bem-estar', (
        'allpfit', 'smart fit', 'smartfit', 'bluefit', 'academia', 'crossfit',
        'pilates',
        'wellhub', 'gympass', 'totalpass',
    )),
    ('Pet', (
        'pet gloria', 'petz', 'cobasi', 'petlove', 'magicdog', 'pet shop', 'petshop',
        'veterinar', 'racao',
    )),
    ('Educação', (
        'hubla', 'pycode', 'hotmart', 'kiwify', 'udemy', 'alura', 'rocketseat',
        'coursera',
        'escola', 'colegio', 'faculdade', 'livraria', 'kindle',
    )),
    ('Saúde e Farmácia', (
        'farmacia', 'drogaria', 'drogasil', 'droga raia', 'drogaraia', 'pacheco',
        'indiana',
        'pague menos', 'paguemenos', 'panvel', 'ultrafarma', 'laboratorio', 'clinica',
        'hospital', 'odonto', 'dentista', 'otica',
    )),
    ('Restaurantes e Delivery', (
        'ifood', 'ifd ', 'rappi', 'ubereats', 'churrascaria', 'restaurante',
        'lanchonete',
        'pizzaria', 'hamburguer', 'burger', 'mcdonald', 'bobs', 'bob s',
        'bacio di latte',
        'sorvet', 'acai', 'padaria', 'confeitaria', 'pastelaria', 'cafeteria',
        'starbucks',
        'cacau show', 'outback', 'madero', 'subway',
    )),
    ('Compras Online', (
        'mercadolivre', 'mercado livre', 'shopee', 'amazon', 'aliexpress', 'shein',
        'magalu',
        'magazine luiza', 'kabum', 'americanas', 'casas bahia', 'temu', 'kalinski',
    )),
    ('Mercado', (
        'supermercado', 'hipermercado', 'atacadao', 'assai', 'carrefour', 'extrabom',
        'perim',
        'carone', 'fiorese', 'casagrande', 'hortifruti', 'sacolao', 'acougue',
        'emporio',
        'mercearia', 'mercado ',
    )),
    ('Vestuário e Estilo', (
        'riachuelo', 'renner', 'zara', 'hering', 'centauro', 'netshoes', 'nike',
        'adidas',
        'puma', 'arezzo', 'studio 08', 'barbearia', 'salao', 'boticario', 'natura',
        'sephora',
        'marisa', 'pernambucanas', 'zury',
    )),
    ('Transporte e Carro', (
        'uber', '99pop', '99app', 'posto ', 'ipiranga', 'shell', 'br mania',
        'petrobras',
        'combustivel', 'estacionamento', 'estapar', 'sem parar', 'semparar', 'veloe',
        'conectcar', 'pedagio', 'oficina', 'autopecas', 'pneu', 'detran', 'multa',
    )),
    ('Casa e Utilidades', (
        'leroy merlin', 'glomacol', 'kalunga', 'papelaria', 'camicado', 'tok stok',
        'madeiramadeira', 'telhanorte', 'construcao', 'ferragens', 'moveis',
    )),
    ('Lazer e Viagem', (
        'cinema', 'cinemark', 'kinoplex', 'ingresso', 'sympla', 'eventim', 'eventos',
        'hotel',
        'pousada', 'airbnb', 'booking', 'latam', 'azul linhas', 'gol linhas', 'decolar',
        'localiza', 'movida',
    )),
    ('Pix e Transferências', (
        'pix cred', 'pix ', 'ajuste a debito', 'ajuste a credito', 'transferencia',
    )),
)

PREVIOUS_PLUGGY = {
    'Mercado': (
        'groceries', 'supermarkets',
    ),
    'Restaurantes e Delivery': (
        'eating out', 'restaurants', 'food delivery', 'food and drink', 'coffee',
        'bars',
        'bakery',
    ),
    'Assinaturas e Tech': (
        'digital services', 'electronics', 'telecommunications', 'subscriptions',
        'software',
        'internet',
    ),
    'Compras Online': (
        'online shopping', 'shopping',
    ),
    'Vestuário e Estilo': (
        'clothing', 'apparel', 'sports goods', 'beauty', 'personal care',
    ),
    'Saúde e Farmácia': (
        'pharmacy', 'healthcare', 'health', 'medical',
    ),
    'Transporte e Carro': (
        'gas stations', 'tolls and in vehicle payment', 'taxi and ride-hailing',
        'parking',
        'traffic tickets', 'automotive', 'vehicle maintenance', 'transportation',
        'transport',
    ),
    'Casa e Utilidades': (
        'houseware', 'office supplies', 'home', 'furniture',
    ),
    'Academia e Bem-estar': (
        'wellness and fitness', 'fitness', 'gym',
    ),
    'Educação': (
        'school', 'education', 'books',
    ),
    'Pet': (
        'pet supplies and vet', 'pets',
    ),
    'Lazer e Viagem': (
        'cinema, theater and concerts', 'entertainment', 'tickets', 'accomodation',
        'accommodation', 'travel', 'airlines',
    ),
    'Juros, IOF e Taxas': (
        'tax on financial operations', 'interests charged',
        'late payment and overdraft costs',
        'bank fees', 'taxes', 'fees', 'insurance',
    ),
    'Pix e Transferências': (
        'transfers', 'transfer - pix', 'pix', 'same person transfer',
    ),
    'Outros': (
        'income', 'services', 'investments', 'recorrente prevista', 'compra prevista',
        'outros',
        'other', 'others',
    ),
}


def _previous_category(description, raw, rules):
    from planner.categorization import _match_household_rule, normalize_merchant_text

    normalized = normalize_merchant_text(description)
    rule = _match_household_rule(normalized, rules)
    if rule:
        return rule.category, 'ai' if rule.source == 'ai' else 'rule'
    padded = f'{normalized} '
    for category, keywords in PREVIOUS_MERCHANTS:
        if any(keyword in padded for keyword in keywords):
            return category, 'auto'
    for category, labels in PREVIOUS_PLUGGY.items():
        if raw.lower() in labels:
            return category, 'auto'
    return raw or 'Outros', 'auto'


def _reclassify(apps, schema_editor, resolve):
    Charge = apps.get_model('planner', 'CardStatementCharge')
    Rule = apps.get_model('planner', 'CardCategoryRule')
    alias = schema_editor.connection.alias
    rules = defaultdict(list)
    for rule in Rule.objects.using(alias).iterator(chunk_size=BATCH_SIZE):
        rules[rule.household_id].append(rule)

    charges = (
        Charge.objects.using(alias).exclude(category_source='manual').order_by('pk')
    )
    fields = ['category', 'category_source', 'raw_category']
    batch = []
    for charge in charges.iterator(chunk_size=BATCH_SIZE):
        raw = charge.raw_category or charge.category
        category, source = resolve(
            charge.description, raw, rules.get(charge.household_id)
        )
        if (category, source, raw) == (
            charge.category,
            charge.category_source,
            charge.raw_category,
        ):
            continue
        charge.category = category
        charge.category_source = source
        charge.raw_category = raw
        batch.append(charge)
        if len(batch) == BATCH_SIZE:
            charges.bulk_update(batch, fields, batch_size=BATCH_SIZE)
            batch.clear()
    if batch:
        charges.bulk_update(batch, fields, batch_size=BATCH_SIZE)


def recategorize_forward(apps, schema_editor):
    from planner.categorization import resolve_charge_category

    _reclassify(apps, schema_editor, resolve_charge_category)


def recategorize_backward(apps, schema_editor):
    _reclassify(apps, schema_editor, _previous_category)


class Migration(migrations.Migration):
    dependencies = [('planner', '0010_recategorize_existing_charges')]
    operations = [migrations.RunPython(recategorize_forward, recategorize_backward)]
