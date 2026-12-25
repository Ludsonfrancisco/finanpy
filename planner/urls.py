from django.urls import path

from planner import views

app_name = 'planner'

urlpatterns = [
    path('', views.PlannerMonthView.as_view(), name='month'),
    path('projecao/', views.PlannerProjectionView.as_view(), name='projection'),
    path('cartoes/', views.PlannerCardsView.as_view(), name='cards'),
    path(
        'categorias/',
        views.PlannerCategoriesHubView.as_view(),
        name='categories_hub',
    ),
    path(
        'categorias/triagem/',
        views.CardMerchantTriageView.as_view(),
        name='card_merchant_triage',
    ),
    path(
        'categorias/lote/',
        views.CardBulkCategorizeView.as_view(),
        name='card_bulk_categorize',
    ),
    path(
        'categorias/regras/<int:rule_id>/editar/',
        views.CardCategoryRuleUpdateView.as_view(),
        name='card_category_rule_update',
    ),
    path(
        'categorias/regras/<int:rule_id>/excluir/',
        views.CardCategoryRuleDeleteView.as_view(),
        name='card_category_rule_delete',
    ),
    path('faturas/', views.PlannerCardExpensesView.as_view(), name='card_expenses'),
    path(
        'faturas/compras/<int:charge_id>/categoria/',
        views.CardChargeCategoryUpdateView.as_view(),
        name='card_charge_category',
    ),
    path(
        'faturas/categorizar-auto/',
        views.CardChargesSmartCategorizeView.as_view(),
        name='card_charges_smart_categorize',
    ),
    path(
        'faturas/recorrentes/novo/',
        views.CardRecurringCreateView.as_view(),
        name='card_recurring_create',
    ),
    path(
        'faturas/recorrentes/<int:rule_id>/alternar/',
        views.CardRecurringToggleView.as_view(),
        name='card_recurring_toggle',
    ),
    path(
        'faturas/recorrentes/<int:rule_id>/dispensar-mes/',
        views.CardRecurringSkipMonthView.as_view(),
        name='card_recurring_skip_month',
    ),
    path(
        'faturas/recorrentes/<int:rule_id>/editar/',
        views.CardRecurringUpdateView.as_view(),
        name='card_recurring_edit',
    ),
    path(
        'faturas/recorrentes/<int:rule_id>/excluir/',
        views.CardRecurringDeleteView.as_view(),
        name='card_recurring_delete',
    ),
    path('conexoes/', views.PlannerConnectionsView.as_view(), name='connections'),
    path(
        'conexoes/ciclo/',
        views.PlannerCycleSettingsView.as_view(),
        name='cycle_settings',
    ),
    path(
        'conexoes/sincronizar-cartoes/',
        views.PlannerSyncCardsView.as_view(),
        name='sync_cards',
    ),
    path(
        'conexoes/sync-status/',
        views.PlannerSyncStatusView.as_view(),
        name='sync_status',
    ),
    path(
        'saldos/atualizar/',
        views.PlannerSyncBankBalancesView.as_view(),
        name='sync_bank_balances',
    ),
    path(
        'conexoes/vincular-itens/',
        views.PlannerConnectPluggyItemsView.as_view(),
        name='connect_pluggy_items',
    ),
    path('itens/novo/', views.PlanItemCreateView.as_view(), name='item_create'),
    path(
        'itens/<int:item_id>/editar/',
        views.PlanItemUpdateView.as_view(),
        name='item_edit',
    ),
    path(
        'itens/<int:item_id>/arquivar/',
        views.PlanItemArchiveView.as_view(),
        name='item_archive',
    ),
    path(
        'entradas/<int:item_id>/<str:month_key>/toggle-pago/',
        views.EntryTogglePaidView.as_view(),
        name='entry_toggle_paid',
    ),
    path(
        'entradas/<int:item_id>/<str:month_key>/valor/',
        views.EntryUpdateAmountView.as_view(),
        name='entry_update_amount',
    ),
    path(
        'cartoes/<int:item_id>/<str:month_key>/extrato/',
        views.CardStatementView.as_view(),
        name='card_statement',
    ),
]
