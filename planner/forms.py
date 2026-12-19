from datetime import date
from decimal import Decimal

from django import forms
from django.utils import timezone

from households.models import FinancialOwner
from planner.models import MonthlyPlanItem, normalize_month


class MonthlyPlanItemForm(forms.ModelForm):
    start_month_input = forms.CharField(
        required=False,
        label='Mês inicial',
        widget=forms.TextInput(attrs={'type': 'month'}),
    )
    end_month_input = forms.CharField(
        required=False,
        label='Mês final (opcional)',
        widget=forms.TextInput(attrs={'type': 'month'}),
    )
    paid_this_month = forms.BooleanField(
        required=False,
        label='Já está pago neste mês',
    )

    class Meta:
        model = MonthlyPlanItem
        fields = [
            'direction',
            'name',
            'debt_type',
            'financial_owner',
            'due_day',
            'closing_day',
            'default_amount',
            'credit_limit',
            'percentage_of_income',
            'total_installments',
            'starting_installment',
            'notes',
        ]

    def __init__(self, *args, household=None, default_month=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.household = household
        self.default_month = normalize_month(default_month or timezone.localdate())
        if household is not None:
            self.fields['financial_owner'].queryset = FinancialOwner.objects.filter(
                household=household,
                is_active=True,
            ).order_by('id')
        self.fields['starting_installment'].required = False
        self.fields['default_amount'].required = False
        self.fields['credit_limit'].required = False
        self.fields['closing_day'].required = False

        if self.instance and self.instance.pk:
            self.fields['start_month_input'].initial = f'{self.instance.start_month:%Y-%m}'
            if self.instance.end_month:
                self.fields['end_month_input'].initial = f'{self.instance.end_month:%Y-%m}'
        else:
            self.fields['start_month_input'].initial = f'{self.default_month:%Y-%m}'

    def _parse_ym(self, value: str | None, fallback: date | None = None) -> date | None:
        raw = (value or '').strip()
        if not raw:
            return fallback
        parts = raw.split('-')
        if len(parts) != 2:
            raise forms.ValidationError('Use o formato AAAA-MM.')
        try:
            return date(int(parts[0]), int(parts[1]), 1)
        except ValueError as exc:
            raise forms.ValidationError('Mês inválido.') from exc

    def clean_start_month_input(self):
        return self._parse_ym(
            self.cleaned_data.get('start_month_input'),
            fallback=self.default_month,
        )

    def clean_end_month_input(self):
        return self._parse_ym(
            self.cleaned_data.get('end_month_input'),
            fallback=None,
        )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('starting_installment') is None:
            cleaned['starting_installment'] = 1
        if cleaned.get('default_amount') is None:
            cleaned['default_amount'] = Decimal('0.00')

        direction = cleaned.get('direction')
        if direction == MonthlyPlanItem.INCOME:
            if cleaned.get('debt_type') not in MonthlyPlanItem.INCOME_DEBT_TYPES:
                cleaned['debt_type'] = MonthlyPlanItem.INCOME_FIXED
        return cleaned

    def save(self, commit=True, *, user=None):
        instance = super().save(commit=False)
        if self.household is not None:
            instance.household = self.household
        if user is not None and not instance.created_by_id:
            instance.created_by = user
        instance.start_month = (
            self.cleaned_data.get('start_month_input') or self.default_month
        )
        instance.end_month = self.cleaned_data.get('end_month_input')
        instance.starting_installment = self.cleaned_data.get('starting_installment') or 1
        instance.default_amount = self.cleaned_data.get('default_amount') or Decimal('0.00')
        instance.full_clean()
        if commit:
            instance.save()
        return instance
