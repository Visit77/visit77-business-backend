from django.db.models.signals import pre_save, post_save
from django.dispatch import receiver
from booking.models import Booking
from booking.notification_delivery import ensure_confirmation_jobs


@receiver(pre_save, sender=Booking)
def remember_confirmation_transition(sender, instance, raw=False, update_fields=None, **kwargs):
    instance._new_notification_confirmation = False
    if raw or instance.status != Booking.Status.CONFIRMED:
        return
    if update_fields is not None and 'status' not in update_fields:
        return
    old = None if instance._state.adding else Booking.objects.filter(pk=instance.pk).values_list('status', flat=True).first()
    instance._new_notification_confirmation = old != Booking.Status.CONFIRMED


@receiver(post_save, sender=Booking)
def persist_confirmation_jobs(sender, instance, raw=False, **kwargs):
    if not raw and getattr(instance, '_new_notification_confirmation', False):
        # Persist within the confirmation transaction. No network/Celery call here.
        ensure_confirmation_jobs(instance)
        if instance.source == Booking.Source.HOURLY:
            from booking.hourly_services import notify
            notify(instance, 'new_booking')
