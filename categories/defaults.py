from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from categories.models import Category


@dataclass(frozen=True)
class DefaultCategory:
    name: str
    type: str
    color: str
    is_transfer: bool = False


# Enough to classify a real statement on the first sitting, and no more: a list
# nobody wants to read is a list nobody uses. The household renames and prunes
# from here — seeding runs once, never behind their back.
DEFAULT_CATEGORIES = (
    DefaultCategory('Mercado', Category.EXPENSE, '#2F756A'),
    DefaultCategory('Restaurante', Category.EXPENSE, '#3A8478'),
    DefaultCategory('Transporte', Category.EXPENSE, '#4A9286'),
    DefaultCategory('Casa', Category.EXPENSE, '#5AA093'),
    DefaultCategory('Saúde', Category.EXPENSE, '#B8534F'),
    DefaultCategory('Educação', Category.EXPENSE, '#8E571F'),
    DefaultCategory('Lazer', Category.EXPENSE, '#C7A35A'),
    DefaultCategory('Assinaturas', Category.EXPENSE, '#A6843D'),
    DefaultCategory('Fatura de cartão', Category.EXPENSE, '#23584F'),
    DefaultCategory('Pessoas', Category.EXPENSE, '#6B716C'),
    DefaultCategory('Salário', Category.INCOME, '#2F756A'),
    DefaultCategory('Reembolso', Category.INCOME, '#4A9286'),
    DefaultCategory('Outras receitas', Category.INCOME, '#6B716C'),
    DefaultCategory(
        'Transferência entre contas',
        Category.EXPENSE,
        '#8B8A80',
        is_transfer=True,
    ),
)


def ensure_default_categories(*, household, user):
    """Create the starter categories this household is missing, by name.

    Returns the names actually created, so a caller can report honestly instead
    of claiming work it did not do.
    """
    taken = set(
        Category.objects.filter(household=household).values_list('name', 'type')
    )
    created = []
    for spec in DEFAULT_CATEGORIES:
        if (spec.name, spec.type) in taken:
            continue
        category = Category(
            user=user,
            household=household,
            name=spec.name,
            type=spec.type,
            color=spec.color,
            is_transfer=spec.is_transfer,
        )
        category.full_clean()
        category.save()
        created.append(spec.name)
    return created


PENDING_CATEGORY_NAME = 'Não categorizado'


def ensure_pending_category(*, household, user, transaction_type):
    """The bucket a line waits in until a person decides where it belongs.

    Two ingestions need it — OFX files and Open Finance — so it lives here
    rather than privately inside one of them.
    """
    existing = Category.objects.filter(
        household=household,
        name=PENDING_CATEGORY_NAME,
        type=transaction_type,
    ).first()
    if existing is not None:
        return existing
    try:
        with transaction.atomic():
            category = Category(
                user=user,
                household=household,
                name=PENDING_CATEGORY_NAME,
                type=transaction_type,
            )
            category.full_clean()
            category.save()
            return category
    except (IntegrityError, ValidationError):
        found = Category.objects.filter(
            household=household,
            name=PENDING_CATEGORY_NAME,
            type=transaction_type,
        ).first()
        if found is None:
            raise
        return found

