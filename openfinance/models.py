import uuid

from django.core.exceptions import ValidationError
from django.db import models

from accounts.models import Account

# Observed on a real Meu Pluggy connection: four banks, nine accounts, three
# shapes. Mapping is explicit so a subtype nobody has seen fails loudly instead
# of quietly landing in the wrong kind of account.
ACCOUNT_TYPE_BY_SUBTYPE = {
    ('BANK', 'CHECKING_ACCOUNT'): Account.CHECKING,
    ('BANK', 'SAVINGS_ACCOUNT'): Account.SAVINGS,
    ('CREDIT', 'CREDIT_CARD'): Account.CREDIT,
}


def account_type_for(pluggy_type, pluggy_subtype):
    try:
        return ACCOUNT_TYPE_BY_SUBTYPE[(pluggy_type, pluggy_subtype)]
    except KeyError:
        raise ValueError(
            f'Subtipo Pluggy desconhecido: {pluggy_type}/{pluggy_subtype}.'
        ) from None


class PluggyItem(models.Model):
    """One authorised connection — in practice, one bank."""

    PROFILE_SELF = 'self'
    PROFILE_SPOUSE = 'spouse'
    OWNER_PROFILE_CHOICES = [
        (PROFILE_SELF, 'Eu'),
        (PROFILE_SPOUSE, 'Esposa'),
    ]

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    household = models.ForeignKey(
        'households.Household',
        on_delete=models.PROTECT,
        related_name='pluggy_items',
    )
    owner_profile = models.CharField(
        max_length=12,
        choices=OWNER_PROFILE_CHOICES,
        default=PROFILE_SELF,
    )
    item_id = models.CharField(max_length=64, verbose_name='item Pluggy')
    connector_id = models.PositiveIntegerField()
    connector_name = models.CharField(max_length=100)
    status = models.CharField(max_length=40)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'conexão Pluggy'
        verbose_name_plural = 'conexões Pluggy'
        ordering = ['connector_name', 'item_id']
        constraints = [
            models.UniqueConstraint(
                fields=['household', 'item_id'],
                name='unique_pluggy_item_per_household',
            )
        ]

    def __str__(self):
        return f'{self.connector_name} ({self.item_id})'


class PluggyAccountLink(models.Model):
    """Which ledger account a Pluggy account writes into."""

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    household = models.ForeignKey(
        'households.Household',
        on_delete=models.PROTECT,
        related_name='pluggy_account_links',
    )
    item = models.ForeignKey(
        PluggyItem,
        on_delete=models.PROTECT,
        related_name='account_links',
    )
    pluggy_account_id = models.CharField(max_length=64)
    account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        related_name='pluggy_links',
    )
    pluggy_type = models.CharField(max_length=20)
    pluggy_subtype = models.CharField(max_length=40)
    is_tracked = models.BooleanField(
        default=True,
        verbose_name='trazer lançamentos desta conta',
    )
    synced_balance = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='saldo sincronizado',
    )
    balance_updated_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='saldo atualizado em',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'conta Pluggy vinculada'
        verbose_name_plural = 'contas Pluggy vinculadas'
        ordering = ['pluggy_subtype', 'pluggy_account_id']
        constraints = [
            models.UniqueConstraint(
                fields=['household', 'pluggy_account_id'],
                name='unique_pluggy_account_per_household',
            )
        ]

    def __str__(self):
        return f'{self.pluggy_subtype} → {self.account.name}'

    def clean(self):
        super().clean()
        if self.household_id and self.account_id:
            if self.account.household_id != self.household_id:
                raise ValidationError({'account': 'Conta pertence a outro Lar.'})
        if self.household_id and self.item_id:
            if self.item.household_id != self.household_id:
                raise ValidationError({'item': 'Conexão pertence a outro Lar.'})
