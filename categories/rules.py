from categories.models import CategoryRule
from categories.normalization import normalize_description


def load_rules(household):
    """Read a household's rules once, for callers that classify in bulk."""
    return list(
        CategoryRule.objects.filter(household=household)
        .select_related('category')
        .order_by('pattern')
    )


def match_category(*, description, transaction_type, household=None, rules=None):
    """Return the category a household already taught for this counterpart.

    The longest pattern wins: a rule someone wrote to separate one branch from
    a chain should not lose to the broader rule it was written to refine.
    """
    normalized = normalize_description(description)
    if not normalized:
        return None
    if rules is None:
        rules = load_rules(household)

    best = None
    for rule in rules:
        if rule.category.type != transaction_type:
            continue
        if not rule.pattern or rule.pattern not in normalized:
            continue
        if best is None or len(rule.pattern) > len(best.pattern):
            best = rule
    return best.category if best is not None else None
