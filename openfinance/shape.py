"""Describe the shape of an API response without ever showing its contents.

Field names and types are what a client needs to be written correctly. Balances,
identifiers and merchant names are not, and they are the part that must never
leave the machine that ran the request.
"""

MAX_DEPTH = 8
INDENT = '  '


def describe(value, *, name='response', depth=0):
    """Return lines naming each field and its type, with no values."""
    if depth > MAX_DEPTH:
        return [f'{INDENT * depth}…']

    prefix = INDENT * depth
    if value is None:
        return [f'{prefix}{name}: null']
    if isinstance(value, bool):
        return [f'{prefix}{name}: bool']
    if isinstance(value, dict):
        lines = [f'{prefix}{name}: object']
        for key in sorted(value):
            lines.extend(describe(value[key], name=key, depth=depth + 1))
        return lines
    if isinstance(value, (list, tuple)):
        lines = [f'{prefix}{name}: list[{len(value)}]']
        if value:
            lines.extend(describe(value[0], name='item', depth=depth + 1))
        return lines
    return [f'{prefix}{name}: {type(value).__name__}']


def collect_urls(value):
    """Collect anything that looks like a link the owner has to open."""
    found = set()
    if isinstance(value, str) and value.startswith('http'):
        found.add(value)
    elif isinstance(value, dict):
        for nested in value.values():
            found |= collect_urls(nested)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            found |= collect_urls(nested)
    return found
