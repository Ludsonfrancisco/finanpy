import hashlib
import json
import os
import re
from datetime import date as date_cls
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction as db_transaction
from django.http import JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import TemplateView

from households.mixins import HouseholdContextMixin
from households.models import FinancialOwner
from openfinance.card_sync import (
    sync_household_bank_balances,
    sync_household_cards,
    sync_item_cards_to_planner,
)
from openfinance.client import PluggyClient, PluggyCredentials, PluggyError
from openfinance.models import PluggyAccountLink, PluggyItem
from planner.card_recurring import (
    determine_open_cycle_month,
    normalize_merchant_key,
    reconcile_card_recurring_forecasts,
)
from planner.categorization import (
    apply_category_rules_to_charges,
    apply_manual_charge_category,
    extract_merchant_pattern,
    recategorize_household_charges,
)
from planner.forms import MonthlyPlanItemForm
from planner.models import (
    USD_FORECAST_RATE,
    CardCategoryRule,
    CardRecurringRule,
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
    add_months,
    first_bill_month_for_purchase,
    normalize_month,
)
from planner.services import (
    PENDING_CATEGORIES,
    build_bank_balances_summary,
    build_card_expenses_detail,
    build_cards_and_debts,
    build_categories_hub,
    build_categories_progress,
    build_month_snapshot,
    build_projection_matrix,
    category_charges_for_owner,
    format_month_label,
    format_month_short,
    get_default_active_month,
    get_planning_start_month,
    is_historical_month,
    parse_month_param,
    quantize_money,
)
from planner.templatetags.planner_tags import format_brl_number


def parse_ptbr_decimal(raw: str | None) -> Decimal:
    """Parse pt-BR or standard decimal input into exact Decimal."""
    text = (raw or '').strip().replace('R$', '').replace(' ', '')
    if not text:
        raise ValueError('Informe um valor.')
    if ',' in text and '.' in text:
        # e.g. 1.234,56 -> 1234.56
        text = text.replace('.', '').replace(',', '.')
    elif ',' in text:
        text = text.replace(',', '.')
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError('Valor inválido.') from exc
    if value < Decimal('0.00'):
        raise ValueError('O valor não pode ser negativo.')
    return quantize_money(value)


@lru_cache(maxsize=8)
def _static_asset_version(relative_path: str) -> str:
    """Return short content hash so deploys bust browser/Cloudflare caches."""
    for root in (settings.BASE_DIR / 'static', Path(settings.STATIC_ROOT)):
        candidate = root / relative_path
        if candidate.is_file():
            return hashlib.sha256(candidate.read_bytes()).hexdigest()[:10]
    return '1'


class PlannerBaseMixin(LoginRequiredMixin, HouseholdContextMixin):
    active_tab = 'month'

    def get_current_month(self):
        return parse_month_param(
            self.request.GET.get('mes'),
            fallback=get_default_active_month(self.household),
        )

    def get_owner_param(self):
        raw = (self.request.GET.get('owner') or 'all').strip().lower()
        return raw if raw in {'all', 'self', 'spouse', 'shared'} else 'all'

    def get_shared_context(self):
        household = self.household
        current_month = self.get_current_month()
        cycle_start = get_planning_start_month(household)
        owners = list(
            FinancialOwner.objects.filter(household=household, is_active=True).order_by('id')
        )
        pluggy_items = list(PluggyItem.objects.filter(household=household))
        pluggy_card_links = PluggyAccountLink.objects.filter(
            household=household,
            pluggy_subtype='CREDIT_CARD',
        ).count()
        synced_dates = [
            item.last_synced_at
            for item in pluggy_items
            if item.last_synced_at is not None
        ]
        latest_sync = max(synced_dates) if synced_dates else None
        return {
            'active_tab': self.active_tab,
            'pending_categories_count': category_charges_for_owner(
                household=household,
                owner_param='all',
                include_historical=False,
            )
            .filter(category__in=PENDING_CATEGORIES)
            .count(),
            'planning_start_month': cycle_start,
            'planning_start_key': f'{cycle_start:%Y-%m}' if cycle_start else '',
            'planning_start_label': (
                format_month_label(cycle_start) if cycle_start else ''
            ),
            'is_historical_view': is_historical_month(household, current_month),
            'history_prev_month_key': (
                f'{add_months(cycle_start, -1):%Y-%m}' if cycle_start else ''
            ),
            'owners': owners,
            'item_form': MonthlyPlanItemForm(
                household=household,
                default_month=current_month,
            ),
            'pluggy_items_count': len(pluggy_items),
            'pluggy_card_links_count': pluggy_card_links,
            'bank_balances': build_bank_balances_summary(household=household),
            'pluggy_last_synced_at': latest_sync,
            'pluggy_last_synced_iso': latest_sync.isoformat() if latest_sync else '',
            'pluggy_last_synced_label': (
                timezone.localtime(latest_sync).strftime('%d/%m às %Hh%M')
                if latest_sync
                else ''
            ),
            'current_month_key': f'{current_month:%Y-%m}',
            'planner_css_v': _static_asset_version('css/planner.css'),
            'planner_js_v': _static_asset_version('js/planner.js'),
        }


class PlannerSyncStatusView(PlannerBaseMixin, View):
    """Lightweight JSON endpoint for live header webhook sync notifications."""

    def get(self, request):
        pluggy_items = list(PluggyItem.objects.filter(household=self.household))
        synced_dates = [
            item.last_synced_at
            for item in pluggy_items
            if item.last_synced_at is not None
        ]
        latest_sync = max(synced_dates) if synced_dates else None
        return JsonResponse(
            {
                'last_synced_at': latest_sync.isoformat() if latest_sync else None,
                'last_synced_label': (
                    timezone.localtime(latest_sync).strftime('%d/%m às %Hh%M')
                    if latest_sync
                    else ''
                ),
                'items_count': len(pluggy_items),
            }
        )


def _format_signed_brl(value) -> str:
    if value is None:
        return '—'
    abs_fmt = format_brl_number(abs(value))
    return f'-R$ {abs_fmt}' if value < Decimal('0.00') else f'R$ {abs_fmt}'


def _serialize_bank_balances(summary: dict) -> dict:
    return {
        'total_balance': f"{summary['total_balance']:.2f}",
        'total_balance_fmt': (
            _format_signed_brl(summary['total_balance'])
            if summary['has_synced_balance']
            else '—'
        ),
        'is_negative': summary['is_negative'],
        'has_synced_balance': summary['has_synced_balance'],
        'accounts_count': summary['accounts_count'],
        'synced_count': summary['synced_count'],
        'has_multiple_owners': summary['has_multiple_owners'],
        'last_updated_iso': summary['last_updated_iso'],
        'last_updated_label': summary['last_updated_label'],
        'by_owner': [
            {
                'owner_key': b['owner_key'],
                'owner_label': b['owner_label'],
                'abbr': b['abbr'],
                'total_balance': f"{b['total_balance']:.2f}",
                'total_balance_fmt': (
                    _format_signed_brl(b['total_balance'])
                    if b['has_synced_balance']
                    else '—'
                ),
                'is_negative': b['is_negative'],
                'has_synced_balance': b['has_synced_balance'],
                'accounts_count': b['accounts_count'],
                'synced_count': b['synced_count'],
            }
            for b in summary['by_owner']
        ],
        'accounts': [
            {
                'id': a['id'],
                'bank_name': a['bank_name'],
                'abbr': a['abbr'],
                'subtype_label': a['subtype_label'],
                'owner_key': a['owner_key'],
                'owner_label': a['owner_label'],
                'balance': f"{a['balance']:.2f}" if a['balance'] is not None else None,
                'balance_fmt': _format_signed_brl(a['balance']),
                'is_negative': a['is_negative'],
                'updated_label': a['updated_label'],
            }
            for a in summary['accounts']
        ],
    }


class PlannerSyncBankBalancesView(PlannerBaseMixin, View):
    """Fast balance-only Open Finance refresh for the Saldos em conta modal."""

    def post(self, request):
        result = sync_household_bank_balances(
            household=self.household,
            user=request.user,
        )
        summary = build_bank_balances_summary(household=self.household)
        return JsonResponse(
            {
                'ok': len(result['errors']) == 0,
                'items_processed': result['items_processed'],
                'bank_accounts_synced': result['bank_accounts_synced'],
                'errors': [e['error'] for e in result['errors']],
                'summary': _serialize_bank_balances(summary),
            }
        )


class PlannerMonthView(PlannerBaseMixin, TemplateView):
    template_name = 'planner/month.html'
    active_tab = 'month'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.get_shared_context())
        owner_param = self.get_owner_param()
        snapshot = build_month_snapshot(
            household=self.household,
            month=self.get_current_month(),
            owner_param=owner_param,
        )
        context.update(snapshot)
        context['month_nav_query'] = '&' + urlencode({'owner': owner_param})
        return context


class PlannerProjectionView(PlannerBaseMixin, TemplateView):
    template_name = 'planner/projection.html'
    active_tab = 'projection'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.get_shared_context())
        current_month = self.get_current_month()
        raw_span = self.request.GET.get('meses', '8')
        months_count = 12 if raw_span == '12' else (6 if raw_span == '6' else 8)
        owner_param = self.get_owner_param()
        start_month = current_month
        matrix = build_projection_matrix(
            household=self.household,
            start_month=start_month,
            months_count=months_count,
            owner_param=owner_param,
            current_month=current_month,
        )
        context.update(matrix)
        context['month_nav_query'] = '&' + urlencode(
            {'meses': months_count, 'owner': owner_param}
        )
        return context


class PlannerCardsView(PlannerBaseMixin, TemplateView):
    template_name = 'planner/cards.html'
    active_tab = 'cards'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.get_shared_context())
        owner_param = self.get_owner_param()
        cards_ctx = build_cards_and_debts(
            household=self.household,
            month=self.get_current_month(),
            owner_param=owner_param,
        )
        context.update(cards_ctx)
        context['month_nav_query'] = '&' + urlencode({'owner': owner_param})
        return context


class PlannerCategoriesHubView(PlannerBaseMixin, TemplateView):
    template_name = 'planner/categories_hub.html'
    active_tab = 'categories'

    def get_template_names(self):
        return [self.template_name, 'planner/base_planner.html']

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.get_shared_context())
        hub = build_categories_hub(
            household=self.household,
            month=self.get_current_month(),
            owner_param=self.get_owner_param(),
            tab=self.request.GET.get('aba', 'pending'),
            include_historical=self.request.GET.get('historico') == '1',
        )
        context.update(hub)
        nav_params = {
            'owner': hub['owner_filter'],
            'aba': hub['active_hub_tab'],
        }
        if hub['include_historical']:
            nav_params['historico'] = '1'
        context['month_nav_query'] = '&' + urlencode(nav_params)
        return context


class PlannerCardExpensesView(PlannerBaseMixin, TemplateView):
    template_name = 'planner/card_expenses.html'
    active_tab = 'card_expenses'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.get_shared_context())
        raw_card = (self.request.GET.get('cartao') or '').strip()
        try:
            card_id = int(raw_card) if raw_card else None
        except ValueError:
            card_id = None
        detail = build_card_expenses_detail(
            household=self.household,
            month=self.get_current_month(),
            card_id=card_id,
            kind=self.request.GET.get('tipo', 'all'),
            query=self.request.GET.get('q', ''),
            owner_param=self.get_owner_param(),
        )
        context.update(detail)
        nav_params = {
            'owner': detail['owner_filter'],
            'tipo': detail['kind'],
        }
        if detail['selected_card_id']:
            nav_params['cartao'] = detail['selected_card_id']
        if detail['query']:
            nav_params['q'] = detail['query']
        context['month_nav_query'] = '&' + urlencode(nav_params)
        return context


def _parse_card_recurring_post(request, *, household, target_month):
    """Validate POST payload for creating or updating a CardRecurringRule."""
    raw_card_id = (request.POST.get('item_id') or '').strip()
    try:
        card_pk = int(raw_card_id)
    except ValueError:
        return None, 'Selecione um cartão válido.'

    card_item = get_object_or_404(
        MonthlyPlanItem,
        pk=card_pk,
        household=household,
        debt_type=MonthlyPlanItem.CARD,
        is_active=True,
    )

    name = (request.POST.get('name') or '').strip()[:120]
    if not name:
        return None, 'Informe o nome da assinatura ou gasto recorrente.'

    try:
        amount = parse_ptbr_decimal(request.POST.get('expected_amount'))
    except ValueError as exc:
        return None, str(exc)
    if amount <= Decimal('0.00'):
        return None, 'Informe um valor mensal maior que zero.'

    raw_installments = (request.POST.get('total_installments') or '').strip()
    total_installments = None
    if raw_installments:
        try:
            total_installments = int(raw_installments)
        except ValueError:
            return None, 'Número de parcelas inválido.'
        if not (1 <= total_installments <= 60):
            return None, 'Número de parcelas deve ficar entre 1 e 60.'

    amount_mode = (request.POST.get('amount_mode') or 'installment').strip().lower()
    if amount_mode == 'total' and total_installments and total_installments > 1:
        amount = (amount / Decimal(total_installments)).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )

    raw_purchase_date = (request.POST.get('purchase_date') or '').strip()
    purchase_date = None
    if raw_purchase_date:
        try:
            purchase_date = date_cls.fromisoformat(raw_purchase_date)
        except ValueError:
            return None, 'Data da compra inválida.'

    raw_start_month = (request.POST.get('start_month') or '').strip()
    explicit_start_month = None
    if raw_start_month:
        parsed_sm = parse_month_param(raw_start_month, fallback=None)
        if re.match(r'^\d{4}-\d{2}$', raw_start_month):
            explicit_start_month = parsed_sm

    if explicit_start_month is not None:
        resolved_start_month = explicit_start_month
    elif purchase_date is not None:
        resolved_start_month = first_bill_month_for_purchase(
            purchase_date=purchase_date,
            closing_day=card_item.closing_day,
            due_day=card_item.due_day,
        )
    elif total_installments is not None:
        resolved_start_month = target_month
    else:
        resolved_start_month = None

    raw_expected_day = (request.POST.get('expected_day') or '').strip()
    if purchase_date is not None and not raw_expected_day:
        expected_day = purchase_date.day
    else:
        try:
            expected_day = int(raw_expected_day or '10')
        except ValueError:
            expected_day = 10
    if not (1 <= expected_day <= 31):
        return None, 'Dia previsto deve ficar entre 1 e 31.'

    raw_pattern = (request.POST.get('match_pattern') or '').strip()
    pattern = normalize_merchant_key(raw_pattern or name)
    if len(pattern) < 3:
        return None, 'Informe pelo menos 3 caracteres para reconhecer a compra na fatura.'

    currency_code = (request.POST.get('currency_code') or 'BRL').strip().upper()
    if currency_code not in {'BRL', 'USD'}:
        currency_code = 'BRL'
    if currency_code == 'USD':
        foreign_amount = amount
        expected_brl = (amount * USD_FORECAST_RATE).quantize(Decimal('0.01'))
    else:
        foreign_amount = None
        expected_brl = amount

    return {
        'card_item': card_item,
        'name': name,
        'pattern': pattern,
        'currency_code': currency_code,
        'foreign_amount': foreign_amount,
        'expected_brl': expected_brl,
        'expected_day': expected_day,
        'purchase_date': purchase_date,
        'start_month': resolved_start_month,
        'total_installments': total_installments,
    }, None


def _clean_faturas_owner(raw: str | None) -> str:
    val = (raw or '').strip().lower()
    return val if val in {'all', 'self', 'spouse'} else ''


def _card_recurring_query(month_key: str, card_param: str, owner_param: str = '') -> str:
    parts = [f'mes={month_key}']
    clean_owner = _clean_faturas_owner(owner_param)
    if clean_owner:
        parts.append(f'owner={clean_owner}')
    if card_param:
        parts.append(f'cartao={card_param}')
    return '?' + '&'.join(parts)


def _card_recurring_saved_message(rule: CardRecurringRule, *, verb: str) -> str:
    if rule.total_installments and rule.start_month:
        first_label = (
            f'{format_month_short(rule.start_month)}/'
            f'{str(rule.start_month.year)[2:]}'
        )
        return (
            f'"{rule.name}" {verb} ({rule.total_installments}x de R$ '
            f'{format_brl_number(rule.expected_amount)}, 1ª fatura em {first_label}).'
        )
    return (
        f'Recorrência "{rule.name}" {verb}. Ela entra como prevista e sai sozinha '
        'quando a fatura debitar.'
    )


class CardRecurringCreateView(PlannerBaseMixin, View):
    def post(self, request):
        month_key = (request.POST.get('mes') or '').strip()
        target_month = parse_month_param(month_key)
        owner_param = _clean_faturas_owner(request.POST.get('owner') or request.GET.get('owner'))
        redirect_url = (
            f"{reverse('planner:card_expenses')}"
            f"{_card_recurring_query(f'{target_month:%Y-%m}', '', owner_param)}"
        )
        raw_card_id = (request.POST.get('item_id') or '').strip()
        try:
            card_pk = int(raw_card_id)
        except ValueError:
            messages.error(request, 'Selecione um cartão válido.')
            return redirect(redirect_url)

        redirect_url = (
            f"{reverse('planner:card_expenses')}"
            f"{_card_recurring_query(f'{target_month:%Y-%m}', str(card_pk), owner_param)}"
        )
        data, error = _parse_card_recurring_post(
            request,
            household=self.household,
            target_month=target_month,
        )
        if error:
            messages.error(request, error)
            return redirect(redirect_url)

        card_item = data['card_item']
        rule, _ = CardRecurringRule.objects.get_or_create(
            household=self.household,
            item=card_item,
            match_pattern=data['pattern'],
            defaults={
                'name': data['name'],
                'currency_code': data['currency_code'],
                'foreign_amount': data['foreign_amount'],
                'expected_amount': data['expected_brl'],
                'expected_day': data['expected_day'],
                'purchase_date': data['purchase_date'],
                'start_month': data['start_month'],
                'total_installments': data['total_installments'],
                'auto_detected': False,
                'is_active': True,
                'is_dismissed': False,
            },
        )
        rule.name = data['name']
        rule.currency_code = data['currency_code']
        rule.foreign_amount = data['foreign_amount']
        rule.expected_amount = data['expected_brl']
        rule.expected_day = data['expected_day']
        rule.purchase_date = data['purchase_date']
        rule.start_month = data['start_month']
        rule.total_installments = data['total_installments']
        rule.auto_detected = False
        rule.is_active = True
        rule.is_dismissed = False
        rule.full_clean()
        rule.save()

        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=card_item,
            open_cycle_month=determine_open_cycle_month(card_item),
            months_ahead=12,
            sync_entry_totals=True,
        )
        messages.success(request, _card_recurring_saved_message(rule, verb='salva'))
        return redirect(redirect_url)


class CardRecurringUpdateView(PlannerBaseMixin, View):
    active_tab = 'card_expenses'

    def get(self, request, rule_id):
        rule = get_object_or_404(
            CardRecurringRule.objects.select_related('item'),
            pk=rule_id,
            household=self.household,
        )
        target_month = parse_month_param(request.GET.get('mes'))
        month_key = f'{target_month:%Y-%m}'
        raw_card_param = (request.GET.get('cartao') or '').strip()
        selected_card_id = raw_card_param if raw_card_param.isdigit() else ''
        card_items = list(
            MonthlyPlanItem.objects.filter(
                household=self.household,
                debt_type=MonthlyPlanItem.CARD,
                is_active=True,
            ).order_by('sort_order', 'name')
        )
        display_amount = (
            rule.foreign_amount
            if (rule.currency_code == 'USD' and rule.foreign_amount)
            else rule.expected_amount
        )
        context = self.get_shared_context()
        context.update(
            {
                'rule': rule,
                'card_items': card_items,
                'month_key': month_key,
                'selected_card_id': selected_card_id,
                'display_amount': display_amount,
            }
        )
        return render(request, 'planner/card_recurring_edit.html', context)

    def post(self, request, rule_id):
        rule = get_object_or_404(
            CardRecurringRule.objects.select_related('item'),
            pk=rule_id,
            household=self.household,
        )
        target_month = parse_month_param(request.POST.get('mes'))
        month_key = f'{target_month:%Y-%m}'
        card_param = (request.POST.get('cartao') or '').strip()
        owner_param = _clean_faturas_owner(request.POST.get('owner') or request.GET.get('owner'))
        query = _card_recurring_query(month_key, card_param, owner_param)
        edit_url = f"{reverse('planner:card_recurring_edit', kwargs={'rule_id': rule.pk})}{query}"
        list_url = f"{reverse('planner:card_expenses')}{query}#novo-previsto"

        data, error = _parse_card_recurring_post(
            request,
            household=self.household,
            target_month=target_month,
        )
        if error:
            messages.error(request, error)
            return redirect(edit_url)

        new_card = data['card_item']
        collision = (
            CardRecurringRule.objects.filter(
                household=self.household,
                item=new_card,
                match_pattern=data['pattern'],
            )
            .exclude(pk=rule.pk)
            .exists()
        )
        if collision:
            messages.error(
                request,
                'Já existe outra regra com esse mesmo texto de reconhecimento neste cartão.',
            )
            return redirect(edit_url)

        with db_transaction.atomic():
            old_item = rule.item
            rule.item = new_card
            rule.name = data['name']
            rule.match_pattern = data['pattern']
            rule.currency_code = data['currency_code']
            rule.foreign_amount = data['foreign_amount']
            rule.expected_amount = data['expected_brl']
            rule.expected_day = data['expected_day']
            rule.purchase_date = data['purchase_date']
            rule.start_month = data['start_month']
            rule.total_installments = data['total_installments']
            rule.auto_detected = False
            rule.full_clean()
            rule.save()

            CardStatementCharge.objects.filter(
                household=self.household,
                recurring_rule=rule,
            ).delete()

            reconcile_card_recurring_forecasts(
                household=self.household,
                plan_item=new_card,
                open_cycle_month=determine_open_cycle_month(new_card),
                months_ahead=12,
                sync_entry_totals=True,
            )
            if old_item.pk != new_card.pk:
                reconcile_card_recurring_forecasts(
                    household=self.household,
                    plan_item=old_item,
                    open_cycle_month=determine_open_cycle_month(old_item),
                    months_ahead=12,
                    sync_entry_totals=True,
                )

        messages.success(request, _card_recurring_saved_message(rule, verb='atualizada'))
        return redirect(list_url)


class CardRecurringDeleteView(PlannerBaseMixin, View):
    def post(self, request, rule_id):
        rule = get_object_or_404(
            CardRecurringRule.objects.select_related('item'),
            pk=rule_id,
            household=self.household,
        )
        target_month = parse_month_param(request.POST.get('mes'))
        month_key = f'{target_month:%Y-%m}'
        card_param = (request.POST.get('cartao') or '').strip()
        owner_param = _clean_faturas_owner(request.POST.get('owner') or request.GET.get('owner'))
        query = _card_recurring_query(month_key, card_param, owner_param)

        rule_name = rule.name
        rule_item = rule.item
        was_auto = rule.auto_detected

        with db_transaction.atomic():
            rule.delete()
            reconcile_card_recurring_forecasts(
                household=self.household,
                plan_item=rule_item,
                open_cycle_month=determine_open_cycle_month(rule_item),
                months_ahead=12,
                sync_entry_totals=True,
            )

        if was_auto:
            messages.success(
                request,
                f'"{rule_name}" excluída das projeções. Como ela foi detectada '
                'automaticamente, use "Pausar" se quiser impedir que volte na próxima sincronização.',
            )
        else:
            messages.success(request, f'"{rule_name}" excluída das projeções.')
        return redirect(f"{reverse('planner:card_expenses')}{query}#novo-previsto")


class CardRecurringSkipMonthView(PlannerBaseMixin, View):
    def post(self, request, rule_id):
        rule = get_object_or_404(
            CardRecurringRule.objects.select_related('item'),
            pk=rule_id,
            household=self.household,
        )
        target_month = parse_month_param(request.POST.get('mes'))
        month_key = f'{target_month:%Y-%m}'
        month_label = format_month_label(target_month)
        card_param = (request.POST.get('cartao') or '').strip()
        owner_param = _clean_faturas_owner(request.POST.get('owner') or request.GET.get('owner'))
        query = _card_recurring_query(month_key, card_param, owner_param)

        now_skipped = rule.toggle_skip_month(target_month)
        open_cycle = min(determine_open_cycle_month(rule.item), target_month)
        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=rule.item,
            open_cycle_month=open_cycle,
            months_ahead=12,
            sync_entry_totals=True,
        )

        if now_skipped:
            messages.success(
                request,
                f'"{rule.name}" retirado só de {month_label}. '
                'Os próximos meses seguem mantidos.',
            )
        else:
            messages.success(
                request,
                f'"{rule.name}" restaurado em {month_label}.',
            )
        return redirect(f"{reverse('planner:card_expenses')}{query}#novo-previsto")


class CardRecurringToggleView(PlannerBaseMixin, View):
    def post(self, request, rule_id):
        rule = get_object_or_404(
            CardRecurringRule,
            pk=rule_id,
            household=self.household,
        )
        month_key = (request.POST.get('mes') or '').strip()
        target_month = parse_month_param(month_key)

        if rule.is_active and not rule.is_dismissed:
            rule.is_active = False
            rule.is_dismissed = True
            status_msg = f'"{rule.name}" foi pausada nas projeções.'
        else:
            rule.is_active = True
            rule.is_dismissed = False
            status_msg = f'"{rule.name}" foi reativada nas projeções.'
        rule.save(update_fields=['is_active', 'is_dismissed', 'updated_at'])

        reconcile_card_recurring_forecasts(
            household=self.household,
            plan_item=rule.item,
            open_cycle_month=determine_open_cycle_month(rule.item),
            months_ahead=12,
            sync_entry_totals=True,
        )
        messages.success(request, status_msg)
        card_param = (request.POST.get('cartao') or '').strip()
        owner_param = _clean_faturas_owner(request.POST.get('owner') or request.GET.get('owner'))
        query = _card_recurring_query(f'{target_month:%Y-%m}', card_param, owner_param)
        return redirect(f"{reverse('planner:card_expenses')}{query}")


class PlannerConnectionsView(PlannerBaseMixin, TemplateView):
    template_name = 'planner/connections.html'
    active_tab = 'connections'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.get_shared_context())
        items = list(
            PluggyItem.objects.filter(household=self.household).prefetch_related('account_links')
        )
        pluggy_self_list = [
            i for i in items if i.owner_profile == PluggyItem.PROFILE_SELF
        ]
        pluggy_spouse_list = [
            i for i in items if i.owner_profile == PluggyItem.PROFILE_SPOUSE
        ]
        has_gemini_key = bool(os.environ.get('GEMINI_API_KEY', '').strip())
        has_telegram_token = bool(os.environ.get('TELEGRAM_BOT_TOKEN', '').strip())
        has_whatsapp_config = bool(
            os.environ.get('WHATSAPP_VERIFY_TOKEN', '').strip()
            or os.environ.get('WHATSAPP_WEBHOOK_SECRET', '').strip()
        )
        has_mcp_token = bool(os.environ.get('LAR_FINANCE_API_TOKEN', '').strip())
        active_channels_count = sum(
            (has_gemini_key, has_telegram_token, has_whatsapp_config, has_mcp_token)
        )
        context.update(
            {
                'pluggy_items': items,
                'pluggy_self_list': pluggy_self_list,
                'pluggy_spouse_list': pluggy_spouse_list,
                'pluggy_self_items': len(pluggy_self_list),
                'pluggy_spouse_items': len(pluggy_spouse_list),
                'has_pluggy_self': bool(os.environ.get('PLUGGY_CLIENT_ID', '').strip()),
                'has_pluggy_spouse': bool(
                    os.environ.get('PLUGGY_SPOUSE_CLIENT_ID', '').strip()
                ),
                'has_pluggy_webhook_secret': bool(
                    os.environ.get('PLUGGY_WEBHOOK_SECRET', '').strip()
                ),
                'has_gemini_key': has_gemini_key,
                'has_telegram_token': has_telegram_token,
                'has_whatsapp_config': has_whatsapp_config,
                'has_mcp_token': has_mcp_token,
                'active_channels_count': active_channels_count,
            }
        )
        return context


class PlannerCycleSettingsView(PlannerBaseMixin, View):
    """Update the household's annual cycle start month (preserving older months as history)."""

    def post(self, request):
        raw = (request.POST.get('planning_start_month') or '').strip()
        if not raw:
            self.household.planning_start_month = None
            self.household.save(update_fields=['planning_start_month', 'updated_at'])
            messages.success(
                request,
                'Corte de ciclo anual removido. Todos os meses ficam ativos.',
            )
            return redirect(reverse('planner:connections'))

        if not re.match(r'^\d{4}-\d{2}$', raw):
            messages.error(request, 'Informe um mês válido no formato AAAA-MM.')
            return redirect(reverse('planner:connections'))

        year_s, month_s = raw.split('-')
        try:
            start_date = normalize_month(date_cls(int(year_s), int(month_s), 1))
        except ValueError:
            messages.error(request, 'Informe um mês válido no formato AAAA-MM.')
            return redirect(reverse('planner:connections'))

        self.household.planning_start_month = start_date
        self.household.save(update_fields=['planning_start_month', 'updated_at'])
        messages.success(
            request,
            f'Ciclo anual configurado para iniciar em {format_month_label(start_date)}. '
            'Meses anteriores permanecem preservados como histórico.',
        )
        return redirect(reverse('planner:connections'))


class PlannerSyncCardsView(PlannerBaseMixin, View):
    def post(self, request):
        profile = (request.POST.get('profile') or 'all').strip().lower()
        if profile not in {'self', 'spouse', 'all'}:
            profile = 'all'

        summary = sync_household_cards(
            household=self.household,
            user=request.user,
            profile=profile,
        )
        if 'application/json' in (request.headers.get('Accept') or ''):
            return JsonResponse(summary)

        if summary['errors']:
            messages.error(
                request,
                'A sincronização terminou com erro: '
                + '; '.join(e['error'] for e in summary['errors'])[:240],
            )
        elif summary['items_processed'] == 0:
            messages.error(
                request,
                'Nenhuma conexão Open Finance encontrada para este perfil.',
            )
        else:
            messages.success(
                request,
                f"{summary['cards_synced']} cartão(ões) sincronizado(s), "
                f"{summary['entries_updated']} fatura(s) atualizada(s).",
            )
        return redirect(reverse('planner:connections'))


_ITEM_ID_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')


class PlannerConnectPluggyItemsView(PlannerBaseMixin, View):
    def post(self, request):
        wants_json = 'application/json' in (request.headers.get('Accept') or '')
        profile = (request.POST.get('profile') or 'self').strip().lower()
        if profile not in {PluggyItem.PROFILE_SELF, PluggyItem.PROFILE_SPOUSE}:
            msg = 'Perfil Pluggy inválido. Escolha Eu ou Esposa.'
            if wants_json:
                return JsonResponse({'error': msg}, status=400)
            messages.error(request, msg)
            return redirect(reverse('planner:connections'))

        raw_ids = request.POST.get('item_ids') or ''
        seen = set()
        item_ids = []
        for tok in re.split(r'[\s,;]+', raw_ids):
            cleaned = tok.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                item_ids.append(cleaned)

        if not item_ids:
            msg = 'Informe pelo menos um Item ID da Pluggy.'
            if wants_json:
                return JsonResponse({'error': msg}, status=400)
            messages.error(request, msg)
            return redirect(reverse('planner:connections'))

        invalid = [item_id for item_id in item_ids if not _ITEM_ID_RE.fullmatch(item_id)]
        if invalid:
            msg = f'Item ID inválido: {", ".join(invalid[:3])}.'
            if wants_json:
                return JsonResponse({'error': msg}, status=400)
            messages.error(request, msg)
            return redirect(reverse('planner:connections'))

        try:
            credentials = PluggyCredentials.from_environment(profile=profile)
        except PluggyError as error:
            msg = str(error)
            if wants_json:
                return JsonResponse({'error': msg}, status=400)
            messages.error(request, msg)
            return redirect(reverse('planner:connections'))

        client = PluggyClient(credentials)
        cards_synced = 0
        entries_updated = 0
        items_processed = 0
        errors = []

        for item_id in item_ids:
            try:
                result = sync_item_cards_to_planner(
                    household=self.household,
                    user=request.user,
                    client=client,
                    item_id=item_id,
                    owner_profile=profile,
                )
                cards_synced += result['cards_synced']
                entries_updated += result['entries_updated']
                items_processed += 1
            except PluggyError as error:
                errors.append({'item_id': item_id, 'error': str(error)})

        payload = {
            'profile': profile,
            'items_processed': items_processed,
            'cards_synced': cards_synced,
            'entries_updated': entries_updated,
            'errors': errors,
        }
        if wants_json:
            return JsonResponse(payload)

        if errors and items_processed == 0:
            messages.error(
                request,
                'Não foi possível conectar os itens: '
                + '; '.join(f"{e['item_id'][:8]}: {e['error']}" for e in errors)[:240],
            )
        elif errors:
            messages.error(
                request,
                f'{items_processed} conexão(ões) vinculada(s) ({cards_synced} cartões), '
                f'mas {len(errors)} item(ns) falharam: '
                + '; '.join(f"{e['item_id'][:8]}: {e['error']}" for e in errors)[:180],
            )
        else:
            messages.success(
                request,
                f'{items_processed} conexão(ões) vinculada(s): {cards_synced} cartão(ões) '
                f'e {entries_updated} fatura(s) atualizada(s).',
            )
        return redirect(reverse('planner:connections'))


class PlanItemCreateView(PlannerBaseMixin, View):
    def post(self, request):
        target_month = parse_month_param(request.POST.get('start_month_input'))
        post_data = request.POST.copy()
        if post_data.get('default_amount'):
            try:
                post_data['default_amount'] = str(
                    parse_ptbr_decimal(post_data.get('default_amount'))
                )
            except ValueError:
                pass
        if post_data.get('percentage_of_income'):
            try:
                post_data['percentage_of_income'] = str(
                    parse_ptbr_decimal(post_data.get('percentage_of_income'))
                )
            except ValueError:
                pass

        form = MonthlyPlanItemForm(
            post_data,
            household=self.household,
            default_month=target_month,
        )
        if form.is_valid():
            item = form.save(user=request.user)
            if form.cleaned_data.get('paid_this_month'):
                MonthlyEntry.objects.update_or_create(
                    household=self.household,
                    item=item,
                    month=normalize_month(item.start_month),
                    defaults={'is_paid': True, 'paid_at': timezone.now()},
                )
            messages.success(request, f'"{item.name}" foi salvo no plano.')
            return redirect(f"{reverse('planner:month')}?mes={item.start_month:%Y-%m}")

        for field, errs in form.errors.items():
            for err in errs:
                messages.error(request, f'{err}')
        return redirect(f"{reverse('planner:month')}?mes={target_month:%Y-%m}")


class PlanItemUpdateView(PlannerBaseMixin, TemplateView):
    template_name = 'planner/item_edit.html'
    active_tab = 'month'

    def get_item(self):
        return get_object_or_404(
            MonthlyPlanItem,
            pk=self.kwargs['item_id'],
            household=self.household,
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.get_shared_context())
        item = self.get_item()
        context['editing_item'] = item
        context['edit_form'] = kwargs.get('edit_form') or MonthlyPlanItemForm(
            instance=item,
            household=self.household,
            default_month=item.start_month,
        )
        return context

    def post(self, request, item_id):
        item = self.get_item()
        post_data = request.POST.copy()
        if post_data.get('default_amount'):
            try:
                post_data['default_amount'] = str(
                    parse_ptbr_decimal(post_data.get('default_amount'))
                )
            except ValueError:
                pass
        if post_data.get('percentage_of_income'):
            try:
                post_data['percentage_of_income'] = str(
                    parse_ptbr_decimal(post_data.get('percentage_of_income'))
                )
            except ValueError:
                pass

        form = MonthlyPlanItemForm(
            post_data,
            instance=item,
            household=self.household,
            default_month=item.start_month,
        )
        if form.is_valid():
            form.save(user=request.user)
            messages.success(request, f'"{item.name}" atualizado.')
            return redirect(reverse('planner:month'))
        return self.render_to_response(self.get_context_data(edit_form=form))


class PlanItemArchiveView(PlannerBaseMixin, View):
    def post(self, request, item_id):
        item = get_object_or_404(
            MonthlyPlanItem,
            pk=item_id,
            household=self.household,
        )
        item.is_active = False
        item.save(update_fields=['is_active', 'updated_at'])
        if request.headers.get('Accept') == 'application/json':
            return JsonResponse({'status': 'archived', 'item_id': item.pk})
        messages.success(request, f'"{item.name}" foi arquivado.')
        return redirect(reverse('planner:month'))


class EntryTogglePaidView(PlannerBaseMixin, View):
    def post(self, request, item_id, month_key):
        item = get_object_or_404(
            MonthlyPlanItem,
            pk=item_id,
            household=self.household,
            is_active=True,
        )
        month = parse_month_param(month_key)
        entry, _ = MonthlyEntry.objects.get_or_create(
            household=self.household,
            item=item,
            month=month,
        )
        entry.is_paid = not entry.is_paid
        entry.paid_at = timezone.now() if entry.is_paid else None
        entry.full_clean()
        entry.save()

        owner_param = request.POST.get('owner') or request.GET.get('owner') or 'all'
        snapshot = build_month_snapshot(
            household=self.household,
            month=month,
            owner_param=owner_param,
        )
        if 'application/json' in (request.headers.get('Accept') or ''):
            return JsonResponse(
                {
                    'item_id': item.pk,
                    'month': f'{month:%Y-%m}',
                    'is_paid': entry.is_paid,
                    'paid_total': f"{snapshot['paid_total']:.2f}",
                    'paid_total_fmt': format_brl_number(snapshot['paid_total']),
                    'remaining_total': f"{snapshot['remaining_total']:.2f}",
                    'remaining_total_fmt': format_brl_number(snapshot['remaining_total']),
                    'paid_pct': snapshot['paid_pct'],
                    'open_count': snapshot['open_count'],
                    'cards_open_total': f"{snapshot['cards_open_total']:.2f}",
                    'cards_open_total_fmt': format_brl_number(snapshot['cards_open_total']),
                    'cards_paid_total_fmt': format_brl_number(snapshot['cards_paid_total']),
                }
            )
        return redirect(f"{reverse('planner:month')}?mes={month:%Y-%m}&owner={owner_param}")


class EntryUpdateAmountView(PlannerBaseMixin, View):
    def post(self, request, item_id, month_key):
        item = get_object_or_404(
            MonthlyPlanItem,
            pk=item_id,
            household=self.household,
            is_active=True,
        )
        month = parse_month_param(month_key)
        try:
            amount = parse_ptbr_decimal(request.POST.get('amount'))
        except ValueError as exc:
            if 'application/json' in (request.headers.get('Accept') or ''):
                return JsonResponse({'error': str(exc)}, status=400)
            messages.error(request, str(exc))
            return redirect(f"{reverse('planner:month')}?mes={month:%Y-%m}")

        entry, _ = MonthlyEntry.objects.get_or_create(
            household=self.household,
            item=item,
            month=month,
        )
        entry.amount = amount
        entry.full_clean()
        entry.save()

        if 'application/json' in (request.headers.get('Accept') or ''):
            snapshot = build_month_snapshot(household=self.household, month=month)
            return JsonResponse(
                {
                    'item_id': item.pk,
                    'month': f'{month:%Y-%m}',
                    'amount': f'{amount:.2f}',
                    'amount_fmt': format_brl_number(amount),
                    'expenses_total_fmt': format_brl_number(snapshot['expenses_total']),
                    'remaining_total_fmt': format_brl_number(snapshot['remaining_total']),
                    'surplus_fmt': format_brl_number(snapshot['surplus']),
                }
            )
        return redirect(f"{reverse('planner:month')}?mes={month:%Y-%m}")


class CardStatementView(PlannerBaseMixin, View):
    def get(self, request, item_id, month_key):
        item = get_object_or_404(
            MonthlyPlanItem,
            pk=item_id,
            household=self.household,
            debt_type=MonthlyPlanItem.CARD,
            is_active=True,
        )
        month = parse_month_param(month_key)
        charges_qs = CardStatementCharge.objects.filter(
            household=self.household,
            item=item,
            bill_month=month,
        )

        months_with_charges = set(
            CardStatementCharge.objects.filter(
                household=self.household,
                item=item,
            )
            .values_list('bill_month', flat=True)
            .distinct()
        )
        months_with_charges.add(month)
        available_months = [
            {
                'key': f'{m:%Y-%m}',
                'label': f'{format_month_short(m)}/{str(m.year)[2:]}',
                'is_current': m == month,
            }
            for m in sorted(months_with_charges)
        ]

        entry = MonthlyEntry.objects.filter(
            household=self.household,
            item=item,
            month=month,
        ).first()
        entry_amount = (
            entry.amount
            if (entry is not None and entry.amount is not None)
            else item.default_amount
        )

        charges = []
        charges_total = Decimal('0.00')
        for ch in charges_qs:
            charges_total += ch.amount
            charges.append(
                {
                    'id': ch.pk,
                    'date': f'{ch.transaction_date:%d/%m/%Y}',
                    'description': ch.description,
                    'category': ch.category,
                    'amount': f'{ch.amount:.2f}',
                    'amount_fmt': format_brl_number(ch.amount),
                    'is_credit': ch.amount < Decimal('0.00'),
                    'installment': ch.installment_short,
                    'is_projected': ch.is_projected,
                    'is_recurring_forecast': bool(ch.recurring_rule_id),
                    'original_currency': ch.original_currency,
                    'original_amount_fmt': (
                        format_brl_number(ch.original_amount)
                        if ch.original_currency != 'BRL' and ch.original_amount is not None
                        else ''
                    ),
                }
            )

        return JsonResponse(
            {
                'item_id': item.pk,
                'card_name': item.name,
                'owner_name': item.financial_owner.name,
                'is_auto': item.pluggy_account_link_id is not None,
                'month_key': f'{month:%Y-%m}',
                'month_label': format_month_label(month),
                'entry_amount_fmt': format_brl_number(quantize_money(entry_amount)),
                'is_paid': bool(entry and entry.is_paid),
                'charges_count': len(charges),
                'charges_total_fmt': format_brl_number(quantize_money(charges_total)),
                'available_months': available_months,
                'charges': charges,
            }
        )


def _redirect_card_expenses_from_post(request):
    params = {}
    for key in ('mes', 'owner', 'cartao', 'tipo', 'q'):
        val = (request.POST.get(key) or request.GET.get(key) or '').strip()
        if val:
            params[key] = val
    base = reverse('planner:card_expenses')
    return redirect(f'{base}?{urlencode(params)}' if params else base)


class CardChargeCategoryUpdateView(PlannerBaseMixin, View):
    """Update a charge's category manually and optionally save a household rule."""

    def post(self, request, charge_id):
        charge = get_object_or_404(
            CardStatementCharge,
            pk=charge_id,
            household=self.household,
        )
        category = (request.POST.get('category') or '').strip()[:80]
        apply_to_merchant = request.POST.get('apply_to_merchant') in {'1', 'true', 'on', 'yes'}
        try:
            result = apply_manual_charge_category(
                household=self.household,
                user=request.user,
                charge=charge,
                category=category,
                apply_to_merchant=apply_to_merchant,
            )
        except ValueError as exc:
            messages.error(request, str(exc))
            return _redirect_card_expenses_from_post(request)

        if result['rule_saved'] and result['updated_count'] > 1:
            messages.success(
                request,
                f"Categoria alterada para {result['category']} em "
                f"{result['updated_count']} compras de \"{result['pattern']}\".",
            )
        elif result['rule_saved']:
            messages.success(
                request,
                f"Categoria alterada para {result['category']} e regra salva "
                f"para \"{result['pattern']}\".",
            )
        else:
            messages.success(request, f"Categoria alterada para {result['category']}.")
        return _redirect_card_expenses_from_post(request)


class CardChargesSmartCategorizeView(PlannerBaseMixin, View):
    """Re-classify non-manual card charges using rules, heuristics, and optional AI."""

    def post(self, request):
        result = recategorize_household_charges(
            household=self.household,
            user=request.user,
            use_ai=True,
        )
        parts = [f"{result['updated_count']} compra(s) atualizada(s)"]
        if result['ai_rules_created']:
            parts.append(f"{result['ai_rules_created']} nova(s) regra(s) via IA")
        if result['remaining_other_count']:
            parts.append(f"{result['remaining_other_count']} em Outros")
        messages.success(request, 'Categorias organizadas: ' + ' · '.join(parts) + '.')
        if (request.POST.get('next') or request.GET.get('next')) == 'categories_hub':
            return _redirect_categories_hub(request)
        return _redirect_card_expenses_from_post(request)


def _redirect_categories_hub(request, *, data=None, tab=None):
    data = request.POST if data is None else data
    params = {}
    for key in ('mes', 'owner', 'aba'):
        value = (data.get(key) or request.GET.get(key) or '').strip()
        if value:
            params[key] = value
    if tab:
        params['aba'] = tab
    base = reverse('planner:categories_hub')
    return redirect(f'{base}?{urlencode(params)}' if params else base)


def _category_post_data(request):
    if request.content_type != 'application/json':
        return request.POST
    payload = json.loads(request.body)
    if not isinstance(payload, dict):
        raise ValueError
    data = QueryDict(mutable=True)
    for key, value in payload.items():
        values = value if isinstance(value, list) else [value]
        if any(not isinstance(v, (str, int)) for v in values):
            raise ValueError
        data.setlist(key, [str(v) for v in values])
    return data


def _selection_values(data, key):
    for value in data.getlist(key):
        values = (
            json.loads(value) if value.lstrip().startswith('[') else value.split(',')
        )
        if not isinstance(values, list):
            raise ValueError
        for part in values:
            if not isinstance(part, (int, str)):
                raise ValueError
            if clean := str(part).strip():
                yield clean


class CardMerchantTriageView(PlannerBaseMixin, View):
    allow_patterns = False

    def post(self, request):
        wants_json = (
            'application/json' in request.headers.get('Accept', '').lower()
            or request.content_type == 'application/json'
        )

        def error(message, status=400):
            if wants_json:
                return JsonResponse(
                    {'status': 'error', 'message': message}, status=status
                )
            messages.error(request, message)
            return _redirect_categories_hub(request)

        try:
            data = _category_post_data(request)
            ids = list(
                dict.fromkeys(int(v) for v in _selection_values(data, 'charge_ids'))
            )
            if any(not 0 < pk < 2**63 for pk in ids):
                raise ValueError
            patterns = (
                set(_selection_values(data, 'patterns'))
                if self.allow_patterns
                else set()
            )
        except ValueError:
            return error('Seleção de compras inválida.')
        category = data.get('category', '').strip()
        if not category:
            return error('Informe uma categoria válida.')
        if not ids and not patterns:
            return error('Selecione pelo menos uma compra.')
        owner = data.get('owner') or self.get_owner_param()
        learn = data.get('apply_to_merchant', '1').lower() in {'1', 'true', 'on', 'yes'}

        with db_transaction.atomic():
            charges = category_charges_for_owner(
                household=self.household, owner_param=owner
            )
            selected = charges.in_bulk(ids)
            if ids and len(selected) != len(ids):
                return error('Compra não encontrada.', 404)
            ordered = [selected[pk] for pk in ids]
            if patterns:
                pending = charges.filter(category__in=PENDING_CATEGORIES).exclude(
                    pk__in=ids
                )
                ordered.extend(
                    ch
                    for ch in pending
                    if (extract_merchant_pattern(ch.description) or ch.description)
                    in patterns
                )
            if not ordered:
                return error('Compra não encontrada.', 404)

            # Never overwrite charges that were manually categorized in another tab
            # since this triage queue was loaded.
            if not self.allow_patterns and any(
                ch.category_source == CardStatementCharge.CATEGORY_SOURCE_MANUAL
                and ch.category not in PENDING_CATEGORIES
                for ch in ordered
            ):
                return error(
                    'Alguma compra já foi categorizada manualmente em outra aba. '
                    'Atualize a lista e tente novamente.',
                    409,
                )

            # A stale group must not teach a rule for a different merchant.
            pattern = data.get('pattern', '').strip()
            if (
                not self.allow_patterns
                and pattern
                and any(
                    (extract_merchant_pattern(ch.description) or ch.description)
                    != pattern
                    for ch in ordered
                )
            ):
                return error('As compras mudaram. Atualize a lista e tente novamente.')

            result = apply_manual_charge_category(
                household=self.household,
                user=request.user,
                charge=ordered[0],
                additional_charges=ordered[1:],
                category=category,
                apply_to_merchant=learn,
            )

        count = result['updated_count']
        message = f'Categoria alterada para {result["category"]} em ' + (
            '1 compra.' if count == 1 else f'{count} compras.'
        )
        if not wants_json:
            messages.success(request, message)
            return _redirect_categories_hub(request, data=data)

        progress = build_categories_progress(
            household=self.household, owner_param=owner
        )
        pending_total = progress.pop('pending_total')
        return JsonResponse(
            {
                'status': 'ok',
                **result,
                **progress,
                'pending_total_fmt': format_brl_number(pending_total),
                'rules_count': CardCategoryRule.objects.filter(
                    household=self.household
                ).count(),
                'message': message,
            }
        )


class CardBulkCategorizeView(CardMerchantTriageView):
    allow_patterns = True


class CardCategoryRuleUpdateView(PlannerBaseMixin, View):
    @db_transaction.atomic
    def post(self, request, rule_id):
        rule = get_object_or_404(CardCategoryRule, household=self.household, pk=rule_id)
        category = request.POST.get('category', '').strip()[:80]
        if not category:
            messages.error(request, 'Informe uma categoria válida.')
            return _redirect_categories_hub(request, tab='rules')
        rule.category = category
        rule.source = CardCategoryRule.SOURCE_MANUAL
        rule.save(update_fields=['category', 'source', 'updated_at'])
        apply_category_rules_to_charges(
            household=self.household, patterns=[rule.match_pattern], category=category
        )
        messages.success(request, 'Regra atualizada.')
        return _redirect_categories_hub(request, tab='rules')


class CardCategoryRuleDeleteView(PlannerBaseMixin, View):
    def post(self, request, rule_id):
        rule = get_object_or_404(CardCategoryRule, household=self.household, pk=rule_id)
        rule.delete()
        messages.success(request, 'Regra excluída.')
        return _redirect_categories_hub(request, tab='rules')
