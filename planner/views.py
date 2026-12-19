import os
import re
from datetime import date as date_cls
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import TemplateView

from households.mixins import HouseholdContextMixin
from households.models import FinancialOwner
from openfinance.card_sync import sync_household_cards, sync_item_cards_to_planner
from openfinance.client import PluggyClient, PluggyCredentials, PluggyError
from openfinance.models import PluggyAccountLink, PluggyItem
from planner.card_recurring import (
    determine_open_cycle_month,
    normalize_merchant_key,
    reconcile_card_recurring_forecasts,
)
from planner.forms import MonthlyPlanItemForm
from planner.models import (
    USD_FORECAST_RATE,
    CardRecurringRule,
    CardStatementCharge,
    MonthlyEntry,
    MonthlyPlanItem,
    add_months,
    first_bill_month_for_purchase,
    normalize_month,
)
from planner.services import (
    build_card_expenses_detail,
    build_cards_and_debts,
    build_month_snapshot,
    build_projection_matrix,
    format_month_label,
    format_month_short,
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


class PlannerBaseMixin(LoginRequiredMixin, HouseholdContextMixin):
    active_tab = 'month'

    def get_current_month(self):
        return parse_month_param(self.request.GET.get('mes'))

    def get_owner_param(self):
        raw = (self.request.GET.get('owner') or 'all').strip().lower()
        return raw if raw in {'all', 'self', 'spouse', 'shared'} else 'all'

    def get_shared_context(self):
        household = self.household
        current_month = self.get_current_month()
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
        return {
            'active_tab': self.active_tab,
            'owners': owners,
            'item_form': MonthlyPlanItemForm(
                household=household,
                default_month=current_month,
            ),
            'pluggy_items_count': len(pluggy_items),
            'pluggy_card_links_count': pluggy_card_links,
            'pluggy_last_synced_at': max(synced_dates) if synced_dates else None,
            'current_month_key': f'{current_month:%Y-%m}',
        }


class PlannerMonthView(PlannerBaseMixin, TemplateView):
    template_name = 'planner/month.html'
    active_tab = 'month'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.get_shared_context())
        snapshot = build_month_snapshot(
            household=self.household,
            month=self.get_current_month(),
            owner_param=self.get_owner_param(),
        )
        context.update(snapshot)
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
        start_month = add_months(current_month, -2) if months_count == 8 else current_month
        matrix = build_projection_matrix(
            household=self.household,
            start_month=start_month,
            months_count=months_count,
            owner_param=self.get_owner_param(),
        )
        context.update(matrix)
        return context


class PlannerCardsView(PlannerBaseMixin, TemplateView):
    template_name = 'planner/cards.html'
    active_tab = 'cards'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.get_shared_context())
        cards_ctx = build_cards_and_debts(
            household=self.household,
            month=self.get_current_month(),
            owner_param=self.get_owner_param(),
        )
        context.update(cards_ctx)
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
        )
        context.update(detail)
        return context


class CardRecurringCreateView(PlannerBaseMixin, View):
    def post(self, request):
        month_key = (request.POST.get('mes') or '').strip()
        target_month = parse_month_param(month_key)
        raw_card_id = (request.POST.get('item_id') or '').strip()
        redirect_url = f"{reverse('planner:card_expenses')}?mes={target_month:%Y-%m}"
        try:
            card_pk = int(raw_card_id)
        except ValueError:
            messages.error(request, 'Selecione um cartão válido.')
            return redirect(redirect_url)

        card_item = get_object_or_404(
            MonthlyPlanItem,
            pk=card_pk,
            household=self.household,
            debt_type=MonthlyPlanItem.CARD,
            is_active=True,
        )
        redirect_url = (
            f"{reverse('planner:card_expenses')}?mes={target_month:%Y-%m}&cartao={card_item.pk}"
        )

        name = (request.POST.get('name') or '').strip()[:120]
        if not name:
            messages.error(request, 'Informe o nome da assinatura ou gasto recorrente.')
            return redirect(redirect_url)

        try:
            amount = parse_ptbr_decimal(request.POST.get('expected_amount'))
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect(redirect_url)
        if amount <= Decimal('0.00'):
            messages.error(request, 'Informe um valor mensal maior que zero.')
            return redirect(redirect_url)

        raw_installments = (request.POST.get('total_installments') or '').strip()
        total_installments = None
        if raw_installments:
            try:
                total_installments = int(raw_installments)
            except ValueError:
                messages.error(request, 'Número de parcelas inválido.')
                return redirect(redirect_url)
            if not (1 <= total_installments <= 60):
                messages.error(request, 'Número de parcelas deve ficar entre 1 e 60.')
                return redirect(redirect_url)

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
                messages.error(request, 'Data da compra inválida.')
                return redirect(redirect_url)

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
            messages.error(request, 'Dia previsto deve ficar entre 1 e 31.')
            return redirect(redirect_url)

        raw_pattern = (request.POST.get('match_pattern') or '').strip()
        pattern = normalize_merchant_key(raw_pattern or name)
        if len(pattern) < 3:
            messages.error(
                request,
                'Informe pelo menos 3 caracteres para reconhecer a compra na fatura.',
            )
            return redirect(redirect_url)

        currency_code = (
            (request.POST.get('currency_code') or 'BRL').strip().upper()
        )
        if currency_code not in {'BRL', 'USD'}:
            currency_code = 'BRL'
        if currency_code == 'USD':
            foreign_amount = amount
            expected_brl = (amount * USD_FORECAST_RATE).quantize(Decimal('0.01'))
        else:
            foreign_amount = None
            expected_brl = amount

        rule, _ = CardRecurringRule.objects.get_or_create(
            household=self.household,
            item=card_item,
            match_pattern=pattern,
            defaults={
                'name': name,
                'currency_code': currency_code,
                'foreign_amount': foreign_amount,
                'expected_amount': expected_brl,
                'expected_day': expected_day,
                'purchase_date': purchase_date,
                'start_month': resolved_start_month,
                'total_installments': total_installments,
                'auto_detected': False,
                'is_active': True,
                'is_dismissed': False,
            },
        )
        rule.name = name
        rule.currency_code = currency_code
        rule.foreign_amount = foreign_amount
        rule.expected_amount = expected_brl
        rule.expected_day = expected_day
        rule.purchase_date = purchase_date
        rule.start_month = resolved_start_month
        rule.total_installments = total_installments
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
        if rule.total_installments and rule.start_month:
            first_label = (
                f'{format_month_short(rule.start_month)}/'
                f'{str(rule.start_month.year)[2:]}'
            )
            messages.success(
                request,
                f'"{rule.name}" salva ({rule.total_installments}x de R$ '
                f'{format_brl_number(rule.expected_amount)}, 1ª fatura em {first_label}).',
            )
        else:
            messages.success(
                request,
                f'Recorrência "{rule.name}" salva. Ela entra como prevista e sai sozinha quando a fatura debitar.',
            )
        return redirect(redirect_url)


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
        suffix = f'&cartao={card_param}' if card_param else ''
        return redirect(f"{reverse('planner:card_expenses')}?mes={target_month:%Y-%m}{suffix}")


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
                'has_gemini_key': bool(os.environ.get('GEMINI_API_KEY', '').strip()),
                'has_telegram_token': bool(
                    os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
                ),
                'has_whatsapp_config': bool(
                    os.environ.get('WHATSAPP_VERIFY_TOKEN', '').strip()
                    or os.environ.get('WHATSAPP_WEBHOOK_SECRET', '').strip()
                ),
                'has_mcp_token': bool(
                    os.environ.get('LAR_FINANCE_API_TOKEN', '').strip()
                ),
            }
        )
        return context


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
