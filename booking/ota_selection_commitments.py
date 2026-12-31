"""OTA pool enrollment guards, independent of shared PMS inventory counters."""
from collections import defaultdict
from datetime import timedelta
from django.utils import timezone
from booking.models import Booking, BookingRoom, Hotel


def ota_commitments_by_date(room_type, start_date):
    now = timezone.now()
    rooms = BookingRoom.objects.filter(
        room_type=room_type, booking__hotel=room_type.hotel,
        booking__source=Booking.Source.OTA,
        booking__inventory_mode=Hotel.InventoryMode.PHYSICAL_ROOM,
        booking__hotel_ota_inventory_released=False,
        booking__status__in=[*Booking.PAYMENT_PENDING_STATUSES,
                            Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN],
        booking__check_out__gt=start_date,
    ).exclude(booking__status__in=Booking.PAYMENT_PENDING_STATUSES,
              booking__hold_expires_at__lte=now).select_related('booking')
    totals = defaultdict(int)
    for room in rooms:
        day = max(room.booking.check_in, start_date)
        while day < room.booking.check_out:
            totals[day] += room.quantity
            day += timedelta(days=1)
    return totals
