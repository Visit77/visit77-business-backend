"""Durable, per-recipient tracking of booking confirmation sends."""
import uuid
from django.db import models
from django.utils import timezone


class BookingNotificationDelivery(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Not sent yet'
        SENDING = 'sending', 'Worker sending'
        SENT = 'sent', 'Transport accepted'
        FAILED = 'failed', 'Send failed - no automatic retry'
        SKIPPED = 'skipped', 'No eligible recipient'
        UNKNOWN = 'unknown', 'Worker stopped during send - review required'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    booking = models.ForeignKey('booking.Booking', on_delete=models.CASCADE, related_name='notification_deliveries')
    channel = models.CharField(max_length=8, choices=[('email', 'Email'), ('sms', 'SMS')])
    recipient_type = models.CharField(max_length=12, choices=[('guest', 'Guest'), ('hotel', 'Hotel'), ('visit77', 'Visit77')])
    recipient = models.CharField(max_length=512, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, null=True, blank=True)
    queued_until = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    lease_token = models.UUIDField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [models.UniqueConstraint(fields=['booking', 'channel', 'recipient_type'], name='booking_noti_role_unique')]
        indexes = [models.Index(fields=['status', 'next_attempt_at', 'queued_until'], name='booking_noti_due_idx')]
