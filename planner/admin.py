from django.contrib import admin

from planner.models import MonthlyEntry, MonthlyPlanItem


@admin.register(MonthlyPlanItem)
class MonthlyPlanItemAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'household',
        'direction',
        'debt_type',
        'financial_owner',
        'due_day',
        'default_amount',
        'is_active',
    )
    list_filter = ('direction', 'debt_type', 'is_active')
    search_fields = ('name', 'notes')


@admin.register(MonthlyEntry)
class MonthlyEntryAdmin(admin.ModelAdmin):
    list_display = ('item', 'month', 'amount', 'is_paid', 'paid_at')
    list_filter = ('is_paid', 'month')
    search_fields = ('item__name',)
