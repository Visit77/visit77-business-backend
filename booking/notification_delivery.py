"""Recover missed jobs, not failed sends. Provider calls run outside DB locks."""
import logging
import uuid
from datetime import timedelta
from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone
from booking.models import Booking, BookingNotificationDelivery as Delivery
from booking.booking_services.sms import normalize_sms_phone_number

logger = logging.getLogger(__name__)
ROLES = {'email': ('guest', 'hotel', 'visit77'), 'sms': ('guest', 'hotel')}
ELIGIBLE_STATUSES = ('confirmed', 'checked_in', 'checked_out')


def ensure_confirmation_jobs(booking):
    if booking.status not in ELIGIBLE_STATUSES:
        return
    Delivery.objects.bulk_create([
        Delivery(booking=booking, channel=channel, recipient_type=role)
        for channel, roles in ROLES.items() for role in roles
    ], ignore_conflicts=True)


def recipient_for(booking, channel, role):
    guests = list(booking.guests.all())
    primary = next((g for g in guests if g.is_primary), guests[0] if guests else None)
    snapshot = booking.hotel.core_snapshot or {}
    if channel == 'email':
        guest = str(booking.contact_email or (primary.email if primary else '') or '').strip()
        hotel = str(snapshot.get('booking_notification_email') or '').strip() if booking.source in {Booking.Source.OTA, Booking.Source.HOURLY} else ''
        visit77 = str(getattr(settings, 'VISIT77_OTA_NOTIFICATION_EMAIL', '') or '').strip() if booking.source == Booking.Source.OTA else ''
        guest_addresses = {guest.casefold(), *(str(g.email or '').strip().casefold() for g in guests)}
        if role == 'guest':
            return guest
        if role == 'hotel':
            return hotel if hotel.casefold() not in guest_addresses else ''
        return visit77 if visit77.casefold() not in guest_addresses | {hotel.casefold()} else ''
    guest = str(booking.contact_phone or (primary.phone if primary else '') or '').strip()
    hotel = str(snapshot.get('booking_notification_phone_number') or '').strip() if booking.source in {Booking.Source.OTA, Booking.Source.HOURLY} else ''
    if role == 'guest':
        return guest
    return hotel if normalize_sms_phone_number(hotel) != normalize_sms_phone_number(guest) else ''


def process_delivery(delivery_id):
    token = uuid.uuid4()
    now = timezone.now()
    claimed = Delivery.objects.filter(pk=delivery_id, status=Delivery.Status.PENDING,
        next_attempt_at__lte=now).update(status=Delivery.Status.SENDING,
            attempts=F('attempts') + 1, lease_token=token,
            lease_until=now + timedelta(seconds=settings.BOOKING_NOTIFICATION_SEND_LEASE_SECONDS),
            queued_until=None, updated_at=now)
    if not claimed:
        return Delivery.objects.filter(pk=delivery_id, status=Delivery.Status.SENT).exists()
    job = Delivery.objects.select_related('booking__hotel').prefetch_related('booking__guests').get(pk=delivery_id)
    base = Delivery.objects.filter(pk=delivery_id, lease_token=token,
        status__in=[Delivery.Status.SENDING, Delivery.Status.UNKNOWN])
    def finish(status, error='', recipient='', **extra):
        return base.update(status=status, last_error=error, recipient=recipient,
            queued_until=None, lease_until=None, updated_at=timezone.now(), **extra)
    if job.booking.status not in ELIGIBLE_STATUSES:
        finish(Delivery.Status.SKIPPED, 'Booking is no longer confirmed.', next_attempt_at=None)
        return False
    recipient = recipient_for(job.booking, job.channel, job.recipient_type)
    if not recipient:
        finish(Delivery.Status.SKIPPED, 'No eligible recipient, or same address as another recipient.', next_attempt_at=None)
        return False
    base.update(recipient=recipient)
    try:
        from booking.tasks import _send_booking_confirmation_email, _send_booking_confirmation_sms
        sender = _send_booking_confirmation_email if job.channel == 'email' else _send_booking_confirmation_sms
        sent = sender(str(job.booking_id), job.recipient_type)
    except Exception as exc:
        # A provider/validation/transport exception is a failed send, never auto-retried.
        finish(Delivery.Status.FAILED, f'{type(exc).__name__}: send failed; automatic retry disabled.',
               recipient=recipient, next_attempt_at=None)
        logger.warning('Booking notification %s failed (%s); no retry', job.pk, type(exc).__name__)
        return False
    if sent:
        finish(Delivery.Status.SENT, recipient=recipient, sent_at=timezone.now(), next_attempt_at=None)
        return True
    # No send occurred and no failure was reported: leave eligible for the next minute.
    finish(Delivery.Status.PENDING, 'Transport did not send.', recipient=recipient,
           next_attempt_at=timezone.now() + timedelta(seconds=60))
    return False


def send_channel(booking_id, channel, recipient_type='all'):
    roles = ROLES[channel]
    if recipient_type != 'all' and recipient_type not in roles:
        raise ValueError(f'Unsupported {channel} recipient_type.')
    booking = Booking.objects.get(pk=booking_id)
    ensure_confirmation_jobs(booking)
    jobs = Delivery.objects.filter(booking=booking, channel=channel)
    if recipient_type != 'all':
        jobs = jobs.filter(recipient_type=recipient_type)
    results = [process_delivery(pk) for pk in jobs.values_list('pk', flat=True)]
    return any(results)


def dispatch_pending_notifications(limit=None, booking_id=None):
    from booking.tasks import send_booking_notification_delivery_task
    now = timezone.now()
    # A dead worker might have submitted the request already. Never blindly resend.
    unknown_count = Delivery.objects.filter(status=Delivery.Status.SENDING, lease_until__lte=now).update(
        status=Delivery.Status.UNKNOWN, next_attempt_at=None,
        last_error='Worker stopped during send; provider outcome unknown. Review required.', updated_at=now)
    limit = limit or settings.BOOKING_NOTIFICATION_RECOVERY_BATCH_SIZE
    due = Delivery.objects.filter(status=Delivery.Status.PENDING, next_attempt_at__lte=now).filter(
        Q(queued_until__isnull=True) | Q(queued_until__lte=now)).order_by('next_attempt_at', 'created_at')
    if booking_id is not None:
        due = due.filter(booking_id=booking_id)
    ids = list(due.values_list('pk', flat=True)[:limit])
    queued = queue_failures = 0
    for pk in ids:
        token = uuid.uuid4()
        claimed = Delivery.objects.filter(pk=pk, status=Delivery.Status.PENDING, next_attempt_at__lte=now).filter(
            Q(queued_until__isnull=True) | Q(queued_until__lte=now)).update(
                queued_until=now + timedelta(seconds=60), lease_token=token, updated_at=now)
        if not claimed:
            continue
        try:
            send_booking_notification_delivery_task.delay(str(pk))
            queued += 1
        except Exception:
            Delivery.objects.filter(pk=pk, status=Delivery.Status.PENDING, lease_token=token).update(
                queued_until=None, last_error='Queue unavailable; pending for next scan.', updated_at=now)
            queue_failures += 1
            logger.warning('Could not queue booking notification %s; remains pending', pk)
    return {'queued': queued, 'queue_failures': queue_failures, 'unknown': unknown_count}
