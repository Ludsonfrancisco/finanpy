import re
import unicodedata

# Four banks, three conventions. Some write "Compra no débito - LOJA", some
# "Compra no débito|LOJA", and some "Pix recebido FULANO" with nothing between.
# Stripping a known prefix from the front handles all three; splitting on a
# separator only ever handled the first.
SEPARATORS = (' - ', '|')

KNOWN_PREFIXES = (
    'TRANSFERENCIA ENVIADA PELO PIX',
    'TRANSFERENCIA RECEBIDA PELO PIX',
    'PAGAMENTO DE BOLETO EFETUADO',
    'TRANSFERENCIA ENVIADA',
    'TRANSFERENCIA RECEBIDA',
    'PAGAMENTO DE BOLETO',
    'PAGAMENTO EFETUADO',
    'DEBITO AUTOMATICO',
    'COMPRA NO DEBITO',
    'COMPRA NO CREDITO',
    'COMPRA NO CARTAO',
    'PIX RECEBIDO',
    'PIX ENVIADO',
)

_TRAILING_NOTE = re.compile(r'\s*\([^()]*\)\s*$')
_LEADING_DOCUMENT = re.compile(r'^[\d.\-/••]{6,}\s+')
_WHITESPACE = re.compile(r'\s+')
# Longest first, so "TRANSFERENCIA ENVIADA PELO PIX" wins over the shorter one
# it starts with.
_ORDERED_PREFIXES = tuple(sorted(KNOWN_PREFIXES, key=len, reverse=True))


def normalize_description(description: str) -> str:
    """Reduce a statement line to the counterpart it names.

    Everything after the name — document number, bank, branch, account — varies
    per transfer and would keep the same merchant from ever matching twice.
    """
    value = _fold(description)
    if not value:
        return ''

    for prefix in _ORDERED_PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix):]
            break

    value = value.lstrip(' -|')
    for separator in SEPARATORS:
        head = value.split(separator)[0].strip()
        if head:
            value = head
    value = _LEADING_DOCUMENT.sub('', value)
    return _fold(_TRAILING_NOTE.sub('', value))


def _fold(value: str) -> str:
    stripped = unicodedata.normalize('NFKD', value or '')
    ascii_only = ''.join(char for char in stripped if not unicodedata.combining(char))
    return _WHITESPACE.sub(' ', ascii_only).strip().upper()
