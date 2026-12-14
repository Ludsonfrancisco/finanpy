import hmac
import os
import uuid

from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed

from households.models import Household, HouseholdMembership


class EnvApiTokenAuthentication(BaseAuthentication):
    """Authenticate personal MCP/server-to-server requests via env Bearer token.

    Returns ``None`` whenever ``LAR_FINANCE_API_TOKEN`` is unset or when the
    provided Bearer token does not match it, allowing DRF to fall through to
    ``DeviceTokenAuthentication`` without ever opening unconfigured access.
    """

    keyword = b'Bearer'

    def authenticate(self, request):
        expected_token = os.environ.get('LAR_FINANCE_API_TOKEN', '').strip()
        if not expected_token:
            return None

        authorization = get_authorization_header(request)
        if not authorization:
            return None

        parts = authorization.split()
        if len(parts) != 2 or parts[0] != self.keyword:
            return None
        if authorization != self.keyword + b' ' + parts[1]:
            return None

        try:
            raw_token = parts[1].decode('utf-8')
        except UnicodeDecodeError:
            return None

        if not hmac.compare_digest(
            raw_token.encode('utf-8'),
            expected_token.encode('utf-8'),
        ):
            return None

        household = self._resolve_household()
        if household is None:
            raise AuthenticationFailed(
                'Nenhum Lar ativo encontrado para o token de API.'
            )

        membership = (
            HouseholdMembership.objects.select_related('user')
            .filter(
                household=household,
                is_active=True,
                user__is_active=True,
            )
            .order_by('pk')
            .first()
        )
        if membership is None:
            raise AuthenticationFailed('Nenhum membro ativo encontrado para o Lar.')

        request.household = household
        return membership.user, 'env_api_token'

    def authenticate_header(self, request):
        return self.keyword.decode('ascii')

    @staticmethod
    def _resolve_household():
        qs = Household.objects.filter(is_active=True)
        scoped_id = os.environ.get('LAR_FINANCE_HOUSEHOLD_ID', '').strip()
        if not scoped_id:
            return qs.order_by('pk').first()

        if scoped_id.isdigit():
            return qs.filter(pk=int(scoped_id)).first()

        try:
            parsed_uuid = uuid.UUID(scoped_id)
        except ValueError:
            return None
        return qs.filter(uuid=parsed_uuid).first()
