"""Eligibility for transferring an ordinary physical room into Hourly PMS."""
from django.db.models import Q
from django.utils import timezone
from zoneinfo import ZoneInfo
from rest_framework.exceptions import ValidationError
from booking.models import Booking, HourlyRoom, HourlyPackageRoomType, PhysicalRoomBlock, RoomAssignment
from booking.hourly_services import overnight_interval


def selection_eligibility(rooms, hotel):
    rooms = list(rooms)
    ids = [room.pk for room in rooms]
    now = timezone.now()
    today = now.astimezone(ZoneInfo(hotel.timezone)).date()
    selected = set(HourlyRoom.objects.filter(physical_room_id__in=ids, is_active=True).values_list('physical_room_id',flat=True))
    linked_types = set(HourlyPackageRoomType.objects.filter(package__hotel=hotel).values_list('room_type_id',flat=True))
    assignments = RoomAssignment.objects.filter(physical_room_id__in=ids, released_at__isnull=True,
        booking_room__booking__status__in=['confirmed','checked_in',*Booking.PAYMENT_PENDING_STATUSES],
    ).exclude(booking_room__booking__source='hourly').filter(
        Q(booking_room__booking__status='checked_in') | Q(booking_room__booking__check_out__gte=today)
    ).select_related('booking_room__booking')
    reserved = set()
    for assignment in assignments:
        booking = assignment.booking_room.booking
        if booking.status in Booking.PAYMENT_PENDING_STATUSES and booking.hold_expires_at and booking.hold_expires_at <= now:
            continue
        if booking.status == 'checked_in' or overnight_interval(hotel, booking.check_in, booking.check_out)[1] > now:
            reserved.add(assignment.physical_room_id)
    blocked = set(PhysicalRoomBlock.objects.filter(physical_room_id__in=ids,is_active=True,
        end_date__gte=today).values_list('physical_room_id',flat=True))
    result = {}
    for room in rooms:
        reason = None
        if room.pk in selected:
            # Existing selections stay enabled in the combined select/deselect UI.
            result[room.pk] = {'can_add_to_hourly': True, 'selection_block_reason': None}
            continue
        if not room.is_active:
            reason = 'inactive_room'
        elif room.room_type_id not in linked_types:
            reason = 'room_type_not_selected'
        elif room.status != 'vacant':
            reason = room.status
        elif room.pk in reserved:
            reason = 'active_reservation'
        elif room.pk in blocked:
            reason = 'active_room_block'
        result[room.pk] = {'can_add_to_hourly': reason is None, 'selection_block_reason': reason}
    return result


def validate_new_selections(rooms, hotel):
    eligibility = selection_eligibility(rooms,hotel)
    errors = {str(pk): value['selection_block_reason'] for pk,value in eligibility.items()
              if not value['can_add_to_hourly']}
    if errors:
        raise ValidationError({'selected_room_ids': errors})
