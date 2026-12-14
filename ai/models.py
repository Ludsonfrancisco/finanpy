from django.db import models


class ChannelConversationState(models.Model):
    TELEGRAM = 'telegram'
    WHATSAPP = 'whatsapp'
    CHANNEL_CHOICES = [
        (TELEGRAM, 'Telegram'),
        (WHATSAPP, 'WhatsApp'),
    ]

    household = models.ForeignKey(
        'households.Household',
        on_delete=models.CASCADE,
        related_name='channel_states',
    )
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES)
    external_chat_id = models.CharField(max_length=120)
    history = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['household', 'channel', 'external_chat_id'],
                name='unique_channel_chat_per_household',
            ),
        ]

    def __str__(self):
        return f'{self.channel}:{self.external_chat_id}'
