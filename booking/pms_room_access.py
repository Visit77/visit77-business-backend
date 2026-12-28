"""Physical rooms enrolled in Hourly PMS are read-only to ordinary PMS."""
from rest_framework.exceptions import ValidationError


def hourly_room_ids():
    from booking.models import HourlyRoom
    return HourlyRoom.objects.filter(is_active=True).values_list('physical_room_id', flat=True)


def is_hourly_room(room):
    config = getattr(room, 'hourly_config', None)
    return bool(config and config.is_active)


def require_pms_room(room):
    if is_hourly_room(room):
        raise ValidationError({'physical_room_id': 'This room belongs to Hourly PMS. Use the hourly endpoints.'})


def require_pms_booking(booking):
    if booking.source == 'hourly' or booking.rooms.filter(
        assignments__released_at__isnull=True,
        assignments__physical_room_id__in=hourly_room_ids(),
    ).exists():
        raise ValidationError({'booking_id': 'Hourly rooms cannot be managed through ordinary PMS.'})
