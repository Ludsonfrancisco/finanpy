from django.urls import path

from api.planner_views import (
    PlannerAskApiView,
    PlannerBalancesApiView,
    PlannerCardsApiView,
    PlannerEntryAmountApiView,
    PlannerEntryPaidApiView,
    PlannerItemDetailApiView,
    PlannerItemsApiView,
    PlannerProjectionApiView,
    PlannerSummaryApiView,
)

urlpatterns = [
    path('summary/', PlannerSummaryApiView.as_view(), name='planner-summary'),
    path('balances/', PlannerBalancesApiView.as_view(), name='planner-balances'),
    path('items/', PlannerItemsApiView.as_view(), name='planner-items'),
    path(
        'items/<int:item_id>/',
        PlannerItemDetailApiView.as_view(),
        name='planner-item-detail',
    ),
    path('projection/', PlannerProjectionApiView.as_view(), name='planner-projection'),
    path('cards/', PlannerCardsApiView.as_view(), name='planner-cards'),
    path(
        'entries/<int:item_id>/<str:month_key>/paid/',
        PlannerEntryPaidApiView.as_view(),
        name='planner-entry-paid',
    ),
    path(
        'entries/<int:item_id>/<str:month_key>/amount/',
        PlannerEntryAmountApiView.as_view(),
        name='planner-entry-amount',
    ),
    path('ask/', PlannerAskApiView.as_view(), name='planner-ask'),
]
