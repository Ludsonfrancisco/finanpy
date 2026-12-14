import json

from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.views import View

from ai.assistant import run_assistant_turn
from households.mixins import HouseholdContextMixin


class AssistantChatView(LoginRequiredMixin, HouseholdContextMixin, View):
    """JSON endpoint for the embedded Lar Finance AI assistant."""

    http_method_names = ['post']

    def post(self, request):
        try:
            body = json.loads(request.body.decode('utf-8') or '{}')
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JsonResponse({'error': 'Corpo JSON inválido.'}, status=400)

        if not isinstance(body, dict):
            return JsonResponse({'error': 'Formato de requisição inválido.'}, status=400)

        raw_message = body.get('message')
        if not isinstance(raw_message, str) or not raw_message.strip():
            return JsonResponse({'error': 'Informe uma mensagem para o assistente.'}, status=400)

        history = body.get('history')
        month = body.get('month')
        month_key = month.strip() if isinstance(month, str) and month.strip() else None

        result = run_assistant_turn(
            household=self.household,
            user=request.user,
            message=raw_message.strip(),
            history=history if isinstance(history, list) else None,
            month_key=month_key,
        )
        return JsonResponse(result)
