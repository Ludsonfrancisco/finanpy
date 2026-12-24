import re
import unicodedata
import uuid
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

USD_FORECAST_RATE = Decimal('6.00')


def normalize_month(value: date) -> date:
    """Return the first day of the calendar month for a given date."""
    return date(value.year, value.month, 1)


def add_months(month_start: date, offset: int) -> date:
    """Shift a month-start date by `offset` calendar months."""
    total = (month_start.year * 12 + (month_start.month - 1)) + offset
    year, zero_month = divmod(total, 12)
    return date(year, zero_month + 1, 1)


def months_between(start: date, target: date) -> int:
    """Return whole calendar months from `start` to `target`."""
    return (target.year - start.year) * 12 + (target.month - start.month)


def first_bill_month_for_purchase(
    *,
    purchase_date: date,
    closing_day: int | None,
    due_day: int | None,
) -> date:
    """Compute first billing month for a purchase given card closing & due days."""
    base = normalize_month(purchase_date)
    if closing_day:
        closing_month = (
            add_months(base, 1) if purchase_date.day > closing_day else base
        )
        if due_day and due_day < closing_day:
            return add_months(closing_month, 1)
        return closing_month
    if due_day and purchase_date.day > due_day:
        return add_months(base, 1)
    return base


class MonthlyPlanItem(models.Model):
    """A single row in the household's monthly financial plan."""

    INCOME = 'income'
    EXPENSE = 'expense'
    DIRECTION_CHOICES = [
        (EXPENSE, 'Saída ou dívida'),
        (INCOME, 'Entrada'),
    ]

    CARD = 'card'
    INSTALLMENT = 'installment'
    LOAN = 'loan'
    FIXED = 'fixed'
    VARIABLE = 'variable'
    AUTO_PERCENT = 'auto_percent'
    INCOME_FIXED = 'income_fixed'
    INCOME_EXTRA = 'income_extra'

    DEBT_TYPE_CHOICES = [
        (CARD, 'Cartão de crédito'),
        (INSTALLMENT, 'Parcelamento'),
        (LOAN, 'Empréstimo'),
        (FIXED, 'Conta fixa'),
        (VARIABLE, 'Variável'),
        (AUTO_PERCENT, 'Regra automática (%)'),
        (INCOME_FIXED, 'Salário / fixa'),
        (INCOME_EXTRA, 'Projeto / extra'),
    ]

    EXPENSE_DEBT_TYPES = {CARD, INSTALLMENT, LOAN, FIXED, VARIABLE, AUTO_PERCENT}
    INCOME_DEBT_TYPES = {INCOME_FIXED, INCOME_EXTRA}

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    household = models.ForeignKey(
        'households.Household',
        on_delete=models.PROTECT,
        related_name='plan_items',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='created_plan_items',
    )
    financial_owner = models.ForeignKey(
        'households.FinancialOwner',
        on_delete=models.PROTECT,
        related_name='plan_items',
    )
    name = models.CharField(max_length=120, verbose_name='nome')
    direction = models.CharField(
        max_length=10,
        choices=DIRECTION_CHOICES,
        default=EXPENSE,
    )
    debt_type = models.CharField(
        max_length=20,
        choices=DEBT_TYPE_CHOICES,
        default=FIXED,
    )
    due_day = models.PositiveSmallIntegerField(null=True, blank=True)
    closing_day = models.PositiveSmallIntegerField(null=True, blank=True)
    default_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    percentage_of_income = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
    )
    start_month = models.DateField()
    end_month = models.DateField(null=True, blank=True)
    total_installments = models.PositiveSmallIntegerField(null=True, blank=True)
    starting_installment = models.PositiveSmallIntegerField(default=1)
    notes = models.CharField(max_length=240, blank=True)
    pluggy_account_link = models.ForeignKey(
        'openfinance.PluggyAccountLink',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='plan_items',
    )
    credit_limit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    available_credit_limit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    limit_updated_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=100)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'item do plano mensal'
        verbose_name_plural = 'itens do plano mensal'
        ordering = ['sort_order', 'due_day', 'name']
        indexes = [
            models.Index(fields=['household', 'direction', 'is_active']),
            models.Index(fields=['household', 'debt_type', 'is_active']),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        errors = {}

        if self.start_month:
            self.start_month = normalize_month(self.start_month)
        if self.end_month:
            self.end_month = normalize_month(self.end_month)

        if self.household_id and self.financial_owner_id:
            if self.financial_owner.household_id != self.household_id:
                errors['financial_owner'] = 'Titular pertence a outro Lar.'

        if self.household_id and self.pluggy_account_link_id:
            if self.pluggy_account_link.household_id != self.household_id:
                errors['pluggy_account_link'] = 'Conta Pluggy pertence a outro Lar.'

        if self.due_day is not None and not (1 <= self.due_day <= 31):
            errors['due_day'] = 'Dia do vencimento deve ficar entre 1 e 31.'

        if self.closing_day is not None and not (1 <= self.closing_day <= 31):
            errors['closing_day'] = 'Dia do fechamento deve ficar entre 1 e 31.'

        if self.default_amount is not None and self.default_amount < Decimal('0.00'):
            errors['default_amount'] = 'O valor não pode ser negativo.'

        if self.credit_limit is not None and self.credit_limit < Decimal('0.00'):
            errors['credit_limit'] = 'O limite do cartão não pode ser negativo.'

        if (
            self.available_credit_limit is not None
            and self.available_credit_limit < Decimal('0.00')
        ):
            errors['available_credit_limit'] = (
                'O limite disponível não pode ser negativo.'
            )

        if self.direction == self.INCOME and self.debt_type not in self.INCOME_DEBT_TYPES:
            self.debt_type = self.INCOME_FIXED
        elif self.direction == self.EXPENSE and self.debt_type not in self.EXPENSE_DEBT_TYPES:
            errors['debt_type'] = 'Tipo de dívida inválido para uma saída.'

        if self.debt_type == self.AUTO_PERCENT:
            pct = self.percentage_of_income
            if pct is None or pct <= Decimal('0.00') or pct > Decimal('100.00'):
                errors['percentage_of_income'] = 'Informe um percentual entre 0,01% e 100%.'
        elif self.percentage_of_income is not None:
            self.percentage_of_income = None

        if self.total_installments is not None:
            if self.total_installments < 1:
                errors['total_installments'] = 'Total de parcelas deve ser pelo menos 1.'
            if self.starting_installment < 1 or self.starting_installment > self.total_installments:
                errors['starting_installment'] = (
                    'Parcela inicial deve ficar entre 1 e o total de parcelas.'
                )
            elif self.start_month and self.end_month is None:
                remaining = self.total_installments - self.starting_installment
                self.end_month = add_months(self.start_month, remaining)

        if self.start_month and self.end_month and self.end_month < self.start_month:
            errors['end_month'] = 'Mês final não pode ser anterior ao mês inicial.'

        if errors:
            raise ValidationError(errors)

    @property
    def best_purchase_day(self) -> int | None:
        if not self.closing_day:
            return None
        return 1 if self.closing_day >= 31 else self.closing_day + 1

    def applies_to_month(self, month: date) -> bool:
        target = normalize_month(month)
        if not self.is_active:
            return False
        if target < normalize_month(self.start_month):
            return False
        if self.end_month and target > normalize_month(self.end_month):
            return False
        return True

    def installment_number_for(self, month: date):
        """Return (current, total) installment tuple for `month`, or None."""
        if not self.total_installments:
            return None
        target = normalize_month(month)
        delta = months_between(normalize_month(self.start_month), target)
        current = self.starting_installment + delta
        if 1 <= current <= self.total_installments:
            return (current, self.total_installments)
        return None


class MonthlyEntry(models.Model):
    """Per-month override and payment status for a MonthlyPlanItem."""

    household = models.ForeignKey(
        'households.Household',
        on_delete=models.PROTECT,
        related_name='plan_entries',
    )
    item = models.ForeignKey(
        MonthlyPlanItem,
        on_delete=models.CASCADE,
        related_name='entries',
    )
    month = models.DateField()
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    is_paid = models.BooleanField(default=False)
    paid_at = models.DateTimeField(null=True, blank=True)
    notes = models.CharField(max_length=200, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'registro mensal'
        verbose_name_plural = 'registros mensais'
        ordering = ['month', 'item_id']
        constraints = [
            models.UniqueConstraint(
                fields=['item', 'month'],
                name='unique_plan_entry_per_item_month',
            ),
        ]
        indexes = [
            models.Index(fields=['household', 'month']),
        ]

    def __str__(self):
        return f'{self.item.name} ({self.month:%Y-%m})'

    def clean(self):
        super().clean()
        errors = {}
        if self.month:
            self.month = normalize_month(self.month)
        if self.household_id and self.item_id:
            if self.item.household_id != self.household_id:
                errors['item'] = 'Item pertence a outro Lar.'
        if self.amount is not None and self.amount < Decimal('0.00'):
            errors['amount'] = 'O valor não pode ser negativo.'
        if errors:
            raise ValidationError(errors)


class CardRecurringRule(models.Model):
    """Recurring credit-card subscription projected until real Pluggy charge arrives."""

    household = models.ForeignKey(
        'households.Household',
        on_delete=models.PROTECT,
        related_name='card_recurring_rules',
    )
    item = models.ForeignKey(
        MonthlyPlanItem,
        on_delete=models.CASCADE,
        related_name='recurring_rules',
    )
    name = models.CharField(max_length=120)
    match_pattern = models.CharField(max_length=120)
    currency_code = models.CharField(max_length=8, default='BRL')
    foreign_amount = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    expected_amount = models.DecimalField(max_digits=12, decimal_places=2)
    expected_day = models.PositiveSmallIntegerField(default=10)
    purchase_date = models.DateField(null=True, blank=True)
    start_month = models.DateField(null=True, blank=True)
    total_installments = models.PositiveSmallIntegerField(null=True, blank=True)
    auto_detected = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    is_dismissed = models.BooleanField(default=False)
    skipped_months = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'recorrência no cartão'
        verbose_name_plural = 'recorrências no cartão'
        ordering = ['item_id', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['household', 'item', 'match_pattern'],
                name='unique_card_recurring_rule',
            ),
        ]

    def __str__(self):
        return f'{self.item.name} — {self.name}'

    @property
    def is_planned_purchase(self) -> bool:
        return self.total_installments is not None

    @property
    def end_month(self) -> date | None:
        if self.start_month and self.total_installments:
            return add_months(self.start_month, self.total_installments - 1)
        return None

    def is_skipped_for(self, month: date) -> bool:
        key = f'{normalize_month(month):%Y-%m}'
        return key in (self.skipped_months or [])

    def toggle_skip_month(self, month: date) -> bool:
        key = f'{normalize_month(month):%Y-%m}'
        current = set(self.skipped_months or [])
        if key in current:
            current.remove(key)
            now_skipped = False
        else:
            current.add(key)
            now_skipped = True
        self.skipped_months = sorted(current)
        self.save(update_fields=['skipped_months', 'updated_at'])
        return now_skipped

    @staticmethod
    def normalize_pattern(text: str | None) -> str:
        raw = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode('ascii').lower()
        raw = re.sub(r'\b\d+/\d+\b', '', raw)
        raw = re.sub(r'[^a-z0-9]+', ' ', raw)
        return re.sub(r'\s+', ' ', raw).strip()[:120]

    def clean(self):
        super().clean()
        errors = {}
        self.match_pattern = self.normalize_pattern(self.match_pattern or self.name)
        if not self.match_pattern:
            errors['match_pattern'] = 'Informe o texto para identificar a compra na fatura.'
        self.currency_code = (self.currency_code or 'BRL').strip().upper()[:8] or 'BRL'
        if self.currency_code == 'USD' and self.foreign_amount is not None:
            if self.foreign_amount <= Decimal('0.00'):
                errors['foreign_amount'] = 'Informe o valor em dólar maior que zero.'
            else:
                self.expected_amount = (self.foreign_amount * USD_FORECAST_RATE).quantize(
                    Decimal('0.01')
                )
        if self.household_id and self.item_id:
            if self.item.household_id != self.household_id:
                errors['item'] = 'Cartão pertence a outro Lar.'
        if self.expected_amount is None or self.expected_amount <= Decimal('0.00'):
            errors['expected_amount'] = 'Informe um valor previsto maior que zero.'
        if self.expected_day is None or not (1 <= self.expected_day <= 31):
            errors['expected_day'] = 'Dia previsto deve ficar entre 1 e 31.'
        if self.start_month:
            self.start_month = normalize_month(self.start_month)
        raw_skipped = self.skipped_months or []
        if not isinstance(raw_skipped, list):
            errors['skipped_months'] = 'Meses dispensados devem ser uma lista.'
        else:
            cleaned_skipped = sorted(
                {
                    str(item).strip()
                    for item in raw_skipped
                    if re.fullmatch(r'\d{4}-\d{2}', str(item).strip())
                }
            )
            self.skipped_months = cleaned_skipped
        if self.total_installments is not None:
            if not (1 <= self.total_installments <= 60):
                errors['total_installments'] = (
                    'Número de parcelas deve ficar entre 1 e 60.'
                )
            if self.start_month is None and self.purchase_date is not None and self.item_id:
                self.start_month = first_bill_month_for_purchase(
                    purchase_date=self.purchase_date,
                    closing_day=self.item.closing_day,
                    due_day=self.item.due_day,
                )
            if self.start_month is None:
                errors['start_month'] = (
                    'Informe a data da compra ou o mês da 1ª fatura.'
                )
        if errors:
            raise ValidationError(errors)


class CardCategoryRule(models.Model):
    """Household-scoped learned category rule for credit-card merchants."""

    SOURCE_MANUAL = 'manual'
    SOURCE_AI = 'ai'
    SOURCE_CHOICES = [
        (SOURCE_MANUAL, 'Manual'),
        (SOURCE_AI, 'IA'),
    ]

    household = models.ForeignKey(
        'households.Household',
        on_delete=models.PROTECT,
        related_name='card_category_rules',
    )
    match_pattern = models.CharField(max_length=120)
    category = models.CharField(max_length=80)
    source = models.CharField(
        max_length=16,
        choices=SOURCE_CHOICES,
        default=SOURCE_MANUAL,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_card_category_rules',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'regra de categoria do cartão'
        verbose_name_plural = 'regras de categoria do cartão'
        ordering = ['match_pattern']
        constraints = [
            models.UniqueConstraint(
                fields=['household', 'match_pattern'],
                name='unique_card_category_rule_per_household',
            ),
        ]

    def __str__(self):
        return f'{self.match_pattern} → {self.category}'

    def clean(self):
        super().clean()
        from planner.categorization import normalize_merchant_text

        errors = {}
        self.match_pattern = normalize_merchant_text(self.match_pattern)
        if len(self.match_pattern) < 3:
            errors['match_pattern'] = (
                'Informe ao menos 3 caracteres para identificar o estabelecimento.'
            )
        self.category = (self.category or '').strip()[:80]
        if not self.category:
            errors['category'] = 'Informe a categoria.'
        if errors:
            raise ValidationError(errors)


class CardStatementCharge(models.Model):
    """Individual purchase or refund synced for a credit card bill month."""

    CATEGORY_SOURCE_AUTO = 'auto'
    CATEGORY_SOURCE_RULE = 'rule'
    CATEGORY_SOURCE_AI = 'ai'
    CATEGORY_SOURCE_MANUAL = 'manual'
    CATEGORY_SOURCE_CHOICES = [
        (CATEGORY_SOURCE_AUTO, 'Automática'),
        (CATEGORY_SOURCE_RULE, 'Regra do Lar'),
        (CATEGORY_SOURCE_AI, 'IA'),
        (CATEGORY_SOURCE_MANUAL, 'Manual'),
    ]

    household = models.ForeignKey(
        'households.Household',
        on_delete=models.PROTECT,
        related_name='card_charges',
    )
    item = models.ForeignKey(
        MonthlyPlanItem,
        on_delete=models.CASCADE,
        related_name='card_charges',
    )
    recurring_rule = models.ForeignKey(
        CardRecurringRule,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='forecast_charges',
    )
    external_id = models.CharField(max_length=128)
    bill_month = models.DateField()
    transaction_date = models.DateField()
    description = models.CharField(max_length=200)
    category = models.CharField(max_length=80, blank=True)
    raw_category = models.CharField(max_length=80, blank=True, default='')
    category_source = models.CharField(
        max_length=16,
        choices=CATEGORY_SOURCE_CHOICES,
        default=CATEGORY_SOURCE_AUTO,
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    original_currency = models.CharField(max_length=8, default='BRL')
    original_amount = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    installment_number = models.PositiveSmallIntegerField(null=True, blank=True)
    total_installments = models.PositiveSmallIntegerField(null=True, blank=True)
    is_projected = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'compra da fatura do cartão'
        verbose_name_plural = 'compras da fatura do cartão'
        ordering = ['-transaction_date', '-amount', 'description']
        constraints = [
            models.UniqueConstraint(
                fields=['household', 'item', 'external_id'],
                name='unique_card_charge_per_item',
            ),
        ]
        indexes = [
            models.Index(fields=['household', 'item', 'bill_month']),
        ]

    def __str__(self):
        return f'{self.item.name} — {self.description} ({self.bill_month:%Y-%m})'

    @property
    def installment_short(self) -> str:
        if self.installment_number and self.total_installments:
            return f'{self.installment_number}/{self.total_installments}'
        return ''

    @property
    def status_kind(self) -> str:
        if self.recurring_rule_id:
            return 'recurring_forecast'
        if self.is_projected:
            return 'installment_forecast'
        if self.amount < Decimal('0.00'):
            return 'credit'
        return 'posted'

    def clean(self):
        super().clean()
        errors = {}
        if self.bill_month:
            self.bill_month = normalize_month(self.bill_month)
        if self.household_id and self.item_id:
            if self.item.household_id != self.household_id:
                errors['item'] = 'Cartão pertence a outro Lar.'
        if errors:
            raise ValidationError(errors)
