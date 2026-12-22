"""Room Quantity cards: configured package types, enabled rooms and live counts."""
from collections import defaultdict
from zoneinfo import ZoneInfo
from django.db.models import Q
from django.utils import timezone
from booking.floor_ordering import floor_sort_key
from booking.models import (Booking, HourlyPackageRoomType, PhysicalRoom, HourlyClosure,
    HourlyReservation)


def room_quantity(hotel, *, package_id=None, room_type_id=None):
    now = timezone.now()
    links = HourlyPackageRoomType.objects.filter(package__hotel=hotel).select_related('package', 'room_type')
    if package_id is not None:
        links = links.filter(package_id=package_id)
    if room_type_id is not None:
        links = links.filter(room_type_id=room_type_id)
    links = list(links.order_by('package__sequence_number', 'room_type__name', 'room_type_id'))
    rooms = list(PhysicalRoom.objects.filter(hotel=hotel, is_active=True,
        room_type_id__in=[link.room_type_id for link in links], hourly_config__is_active=True))
    rooms.sort(key=lambda r: (r.building.casefold(), floor_sort_key(r.floor), r.room_number.casefold(), r.pk))
    room_ids = [room.pk for room in rooms]
    closed_ids = set(HourlyClosure.objects.filter(physical_room_id__in=room_ids, is_active=True,
        start_at__lte=now).filter(Q(end_at__isnull=True) | Q(end_at__gt=now))
        .values_list('physical_room_id', flat=True))
    from booking.hourly_closures import closure_statuses
    statuses = closure_statuses(rooms, hotel)
    active_reservations = HourlyReservation.objects.filter(physical_room_id__in=room_ids,
        stay__booking__hotel=hotel).filter(
        Q(stay__booking__status=Booking.Status.CHECKED_IN)
        | Q(stay__booking__status=Booking.Status.CONFIRMED, stay__end_at__gt=now)
        | Q(stay__booking__status__in=Booking.PAYMENT_PENDING_STATUSES,
            stay__booking__hold_expires_at__gt=now, stay__end_at__gt=now)
    ).values_list('physical_room_id', 'stay_id')
    bookings_by_room = defaultdict(set)
    for physical_room_id, stay_id in active_reservations:
        bookings_by_room[physical_room_id].add(stay_id)
    rooms_by_type = defaultdict(list)
    bookings_by_type = defaultdict(set)
    all_bookings = set()
    for room in rooms:
        booking_ids = bookings_by_room[room.pk]
        bookings_by_type[room.room_type_id].update(booking_ids)
        all_bookings.update(booking_ids)
        rooms_by_type[room.room_type_id].append({
            'id': room.pk, 'room_number': room.room_number, 'room_type_id': room.room_type_id,
            'floor': room.floor, 'building': room.building, 'status': room.status,
            'hourly_enabled': True, 'is_selected': True,
            'is_closed': room.pk in closed_ids, 'booking_count': len(booking_ids),
            **statuses[room.pk],
        })
    cards = []
    for link in links:
        selected = rooms_by_type[link.room_type_id]
        cards.append({
            'id': link.room_type_id, 'core_room_type_id': link.room_type.core_room_type_id,
            'name': link.room_type.name, 'cover_image_url': link.room_type.cover_image_url,
            'core_active': link.room_type.core_active,
            'package_id': link.package_id, 'package_name': link.package.name,
            'package_is_active': link.package.is_active,
            'hourly_room_count': len(selected),
            'closed_room_count': sum(room['has_close_condition'] for room in selected),
            'booking_count': len(bookings_by_type[link.room_type_id]), 'rooms': selected,
        })
    return {
        'hotel_id': hotel.pk, 'timezone': hotel.timezone,
        'as_of': timezone.localtime(now, ZoneInfo(hotel.timezone)),
        'total_hourly_room_count': len(rooms), 'total_closed_room_count': sum(s['has_close_condition'] for s in statuses.values()),
        'total_booking_count': len(all_bookings), 'room_types': cards,
    }
