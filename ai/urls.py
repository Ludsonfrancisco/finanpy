from django.urls import path

from ai.views import AssistantChatView
from ai.webhooks import TelegramWebhookView, WhatsAppWebhookView

app_name = 'ai'

urlpatterns = [
    path('chat/', AssistantChatView.as_view(), name='chat'),
    path('webhooks/telegram/', TelegramWebhookView.as_view(), name='telegram-webhook'),
    path('webhooks/whatsapp/', WhatsAppWebhookView.as_view(), name='whatsapp-webhook'),
]
