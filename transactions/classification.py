from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction as db_transaction

from categories.models import Category, CategoryRule
from categories.normalization import normalize_description
from categories.rules import load_rules, match_category
from transactions.models import Transaction

PENDING_CATEGORY_NAME = 'Não categorizado'


@dataclass(frozen=True)
class PendingGroup:
    """Everything one counterpart is waiting on, as a single decision."""

    pattern: str
    count: int
    total: Decimal
    sample: str
    suggestion: Category | None


def pending_transactions(household):
    """Lines nobody has placed yet — the pending bucket, and only that."""
    return Transaction.objects.filter(
        household=household,
        category__name=PENDING_CATEGORY_NAME,
    ).select_related('category')


def pending_groups(household):
    """Group what is waiting by the counterpart the bank named.

    Grouping folds a longer name into a shorter one it contains, because that
    is exactly how a rule will behave later: the bank truncates the same shop
    two different ways, and teaching "RESTAURANTE PERFIL" already covers
    "RESTAURANTE PERFIL CE". Biggest sums first, so the decisions that move the
    panel are the ones on screen.
    """
    rules = load_rules(household)
    raw = {}
    for item in pending_transactions(household).order_by('date', 'pk'):
        pattern = normalize_description(item.description)
        if not pattern:
            continue
        raw.setdefault(pattern, []).append(item)

    buckets = {}
    for pattern in sorted(raw, key=lambda value: (len(value), value)):
        host = next((kept for kept in buckets if kept in pattern), pattern)
        buckets.setdefault(host, []).extend(raw[pattern])

    groups = []
    for pattern, items in buckets.items():
        sample = items[0].description
        groups.append(
            PendingGroup(
                pattern=pattern,
                count=len(items),
                total=sum((item.amount for item in items), Decimal('0.00')),
                sample=sample,
                suggestion=match_category(
                    description=sample,
                    transaction_type=items[0].type,
                    rules=rules,
                ),
            )
        )
    groups.sort(key=lambda group: (-group.total, group.pattern))
    return groups


@db_transaction.atomic
def apply_classification(*, household, user, assignments):
    """Teach each decision as a rule, then let the rules place the lines.

    Applying through the rules rather than through the exact text keeps one
    mechanism in the product: whatever a rule would recognise on the next
    import is what it recognises now, variants of the same shop included. A
    line someone already placed by hand is never rewritten.
    """
    for pattern, category in assignments.items():
        if category is None:
            continue
        rule = CategoryRule.objects.filter(
            household=household, pattern=pattern
        ).first()
        if rule is None:
            rule = CategoryRule(user=user, household=household, pattern=pattern)
        rule.category = category
        rule.full_clean()
        rule.save()

    rules = load_rules(household)
    moved = 0
    for item in pending_transactions(household):
        category = match_category(
            description=item.description,
            transaction_type=item.type,
            rules=rules,
        )
        if category is None:
            continue
        item.category = category
        item.full_clean()
        item.save()
        moved += 1
    return moved
