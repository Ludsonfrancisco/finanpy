import re
import unicodedata

SEPARATOR = ' - '

# What the bank writes before naming who was paid. The name is what a rule can
# recognise; the verb in front of it is the same on every line of the file.
KNOWN_PREFIXES = frozenset(
    {
        'COMPRA NO DEBITO',
        'COMPRA NO CREDITO',
        'COMPRA NO CARTAO',
        'DEBITO AUTOMATICO',
        'PAGAMENTO DE BOLETO',
        'PAGAMENTO DE BOLETO EFETUADO',
        'TRANSFERENCIA ENVIADA',
        'TRANSFERENCIA RECEBIDA',
        'TRANSFERENCIA ENVIADA PELO PIX',
        'TRANSFERENCIA RECEBIDA PELO PIX',
    }
)

_TRAILING_NOTE = re.compile(r'\s*\([^()]*\)\s*$')
_WHITESPACE = re.compile(r'\s+')


def normalize_description(description: str) -> str:
    """Reduce a statement line to the counterpart it names.

    Everything after the name — document number, bank, branch, account — varies
    per transfer and would keep the same merchant from ever matching twice.
    """
    if not description:
        return ''

    segments = description.split(SEPARATOR)
    if len(segments) > 1 and _fold(segments[0]) in KNOWN_PREFIXES:
        value = _fold(segments[1])
    else:
        value = _fold(description)
    return _fold(_TRAILING_NOTE.sub('', value))


def _fold(value: str) -> str:
    stripped = unicodedata.normalize('NFKD', value)
    ascii_only = ''.join(char for char in stripped if not unicodedata.combining(char))
    return _WHITESPACE.sub(' ', ascii_only).strip().upper()
