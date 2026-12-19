from django.urls import path

from openfinance.webhooks import PluggyWebhookView

app_name = 'openfinance'

urlpatterns = [
    path('webhooks/pluggy/', PluggyWebhookView.as_view(), name='pluggy_webhook'),
]
