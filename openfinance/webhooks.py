"""Webhook endpoint for Pluggy item and transaction update notifications."""

import hmac
import json
import os

from django.http import JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from openfinance.card_sync import sync_item_cards_to_planner
from openfinance.client import PluggyClient, PluggyCredentials, PluggyError
from openfinance.models import PluggyItem

SYNC_EVENTS = frozenset(
    {
        'item/updated',
        'item/created',
        'transactions/created',
        'transactions/updated',
        'transactions/deleted',
    }
)


def _extract_candidate_secret(request) -> str:
    query_secret = (request.GET.get('secret') or '').strip()
    if query_secret:
        return query_secret

    header_secret = (
        request.headers.get('X-Pluggy-Webhook-Secret')
        or request.headers.get('X-Webhook-Secret')
        or ''
    ).strip()
    if header_secret:
        return header_secret

    auth_header = (request.headers.get('Authorization') or '').strip()
    if auth_header.lower().startswith('bearer '):
        return auth_header[7:].strip()

    return ''


def _resolve_household_user(household):
    active_membership = (
        household.memberships.filter(is_active=True)
        .select_related('user')
        .order_by('id')
        .first()
    )
    if active_membership is not None:
        return active_membership.user

    fallback_membership = (
        household.memberships.select_related('user').order_by('id').first()
    )
    return fallback_membership.user if fallback_membership is not None else None


@method_decorator(csrf_exempt, name='dispatch')
class PluggyWebhookView(View):
    """Receive Pluggy webhook notifications and sync matching card items."""

    client_factory = None

    def post(self, request):
        configured = os.environ.get('PLUGGY_WEBHOOK_SECRET', '').strip()
        if not configured:
            return JsonResponse({'error': 'webhook_not_configured'}, status=503)

        candidate = _extract_candidate_secret(request)
        if not candidate or not hmac.compare_digest(candidate, configured):
            return JsonResponse({'error': 'invalid_secret'}, status=403)

        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JsonResponse({'error': 'invalid_json'}, status=400)

        if not isinstance(payload, dict):
            return JsonResponse({'error': 'invalid_json'}, status=400)

        event = str(payload.get('event') or '').strip().lower()
        data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
        item_id = str(payload.get('itemId') or data.get('itemId') or '').strip()

        if event not in SYNC_EVENTS or not item_id:
            return JsonResponse({'status': 'ignored', 'event': event})

        pluggy_items = list(
            PluggyItem.objects.select_related('household').filter(item_id=item_id)
        )
        if not pluggy_items:
            return JsonResponse({'status': 'unknown_item', 'item_id': item_id})

        total_cards = 0
        total_entries = 0

        for pluggy_item in pluggy_items:
            acting_user = _resolve_household_user(pluggy_item.household)
            if acting_user is None:
                continue

            try:
                if self.client_factory is not None:
                    client = self.client_factory(pluggy_item.owner_profile)
                else:
                    credentials = PluggyCredentials.from_environment(
                        profile=pluggy_item.owner_profile
                    )
                    client = PluggyClient(credentials)
                result = sync_item_cards_to_planner(
                    household=pluggy_item.household,
                    user=acting_user,
                    client=client,
                    item_id=pluggy_item.item_id,
                    owner_profile=pluggy_item.owner_profile,
                )
            except PluggyError as exc:
                return JsonResponse(
                    {'status': 'pluggy_error', 'error': str(exc)},
                    status=502,
                )

            total_cards += result['cards_synced']
            total_entries += result['entries_updated']

        return JsonResponse(
            {
                'status': 'synced',
                'event': event,
                'item_id': item_id,
                'cards_synced': total_cards,
                'entries_updated': total_entries,
            }
        )
