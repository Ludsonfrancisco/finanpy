import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from categories.normalization import normalize_description


class Category(models.Model):
    INCOME = 'income'
    EXPENSE = 'expense'

    TYPE_CHOICES = [
        (INCOME, 'Receita'),
        (EXPENSE, 'Despesa'),
    ]

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    sync_version = models.PositiveBigIntegerField(default=1, editable=False)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='categories',
        verbose_name='usuário',
    )
    household = models.ForeignKey(
        'households.Household',
        on_delete=models.PROTECT,
        related_name='categories',
    )
    name = models.CharField(max_length=100, verbose_name='nome')
    type = models.CharField(
        max_length=10,
        choices=TYPE_CHOICES,
        default=EXPENSE,
        verbose_name='tipo',
    )
    color = models.CharField(
        max_length=7,
        default='#10b981',
        verbose_name='cor',
    )
    icon = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        verbose_name='ícone',
    )
    is_transfer = models.BooleanField(
        default=False,
        verbose_name='transferência entre contas',
        help_text=(
            'Movimenta dinheiro entre contas do próprio Lar. Continua no '
            'saldo e fica fora dos totais de gasto.'
        ),
    )
    budget = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        blank=True,
        verbose_name='teto mensal (R$)',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'categoria'
        verbose_name_plural = 'categorias'
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(
                fields=['household', 'name', 'type'],
                name='unique_category_per_household_name_type',
            )
        ]

    def __str__(self):
        return f'{self.name} ({self.get_type_display()})'

    def clean(self):
        super().clean()
        if self.user_id and self.household_id:
            from households.validators import has_active_household_membership

            if not has_active_household_membership(
                user_id=self.user_id,
                household_id=self.household_id,
            ):
                raise ValidationError(
                    {'user': 'Usuário sem associação ativa neste Lar.'}
                )


class CategoryRule(models.Model):
    """A counterpart the household has already classified once.

    The rule is taught by classifying, never managed as a separate chore, and it
    only ever proposes a category for a new line — it never rewrites a
    transaction someone already decided.
    """

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='category_rules',
        verbose_name='usuário',
    )
    household = models.ForeignKey(
        'households.Household',
        on_delete=models.PROTECT,
        related_name='category_rules',
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name='rules',
        verbose_name='categoria',
    )
    pattern = models.CharField(max_length=255, verbose_name='trecho reconhecido')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'regra de categoria'
        verbose_name_plural = 'regras de categoria'
        ordering = ['pattern']
        constraints = [
            models.UniqueConstraint(
                fields=['household', 'pattern'],
                name='unique_category_rule_per_household_pattern',
            )
        ]

    def __str__(self):
        return f'{self.pattern} → {self.category.name}'

    def clean(self):
        super().clean()
        self.pattern = normalize_description(self.pattern)
        if not self.pattern:
            raise ValidationError(
                {'pattern': 'Informe um trecho reconhecível da descrição.'}
            )
        if (
            self.category_id
            and self.household_id
            and self.category.household_id != self.household_id
        ):
            raise ValidationError({'category': 'Categoria pertence a outro Lar.'})
        if self.user_id and self.household_id:
            from households.validators import has_active_household_membership

            if not has_active_household_membership(
                user_id=self.user_id,
                household_id=self.household_id,
            ):
                raise ValidationError(
                    {'user': 'Usuário sem associação ativa neste Lar.'}
                )

    def save(self, *args, **kwargs):
        self.pattern = normalize_description(self.pattern)
        super().save(*args, **kwargs)
