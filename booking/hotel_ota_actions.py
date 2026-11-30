"""Hotel operational annotations, independent of booking/payment status."""
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from booking.models import Booking, HotelOTABookingAction, RoomAssignment, PhysicalRoom
from booking.services import reconcile_daily_inventory_for_room_type


@transaction.atomic
def update_hotel_ota_status(booking, *, status, release_inventory=True, note="", actor_id=""):
    booking = Booking.objects.select_for_update().select_related("hotel").get(pk=booking.pk)
    if booking.source != Booking.Source.OTA:
        raise ValidationError({"booking": "Only OTA bookings support hotel OTA status updates."})
    if not isinstance(status, str) or status not in {"no_show", "cancel", "refund"}:
        raise ValidationError({"status": "Use no_show, cancel, or refund."})
    if not isinstance(release_inventory, bool):
        raise ValidationError({"release_inventory": "Must be a boolean."})
    if not isinstance(note, str) or len(note) > 2000:
        raise ValidationError({"note": "Must be text with at most 2000 characters."})
    if booking.status not in {Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN, Booking.Status.CHECKED_OUT}:
        raise ValidationError({"booking": "Only confirmed, checked-in or checked-out OTA bookings can be annotated."})
    release = True if status in {"cancel", "refund"} else release_inventory
    if booking.hotel_ota_inventory_released and not release:
        raise ValidationError({"release_inventory": "Inventory was already released and cannot be retained by this action."})
    previous_status = booking.hotel_ota_status
    changed_release = release and not booking.hotel_ota_inventory_released
    booking.hotel_ota_status = status
    booking.hotel_ota_note = note.strip()
    booking.hotel_ota_status_updated_at = timezone.now()
    booking.hotel_ota_inventory_released = booking.hotel_ota_inventory_released or release
    booking.save(update_fields=["hotel_ota_status", "hotel_ota_note", "hotel_ota_status_updated_at",
                               "hotel_ota_inventory_released", "updated_at"])
    if changed_release:
        assignments = RoomAssignment.objects.filter(booking_room__booking=booking, released_at__isnull=True)
        room_ids = list(assignments.values_list("physical_room_id", flat=True))
        list(PhysicalRoom.objects.select_for_update().filter(pk__in=room_ids).values_list("id", flat=True))
        assignments.update(released_at=timezone.now())
        occupied_elsewhere = RoomAssignment.objects.filter(physical_room_id__in=room_ids,
            released_at__isnull=True, booking_room__booking__status=Booking.Status.CHECKED_IN
        ).values_list("physical_room_id", flat=True)
        PhysicalRoom.objects.filter(pk__in=room_ids, status=PhysicalRoom.Status.OCCUPIED).exclude(
            pk__in=occupied_elsewhere).update(status=PhysicalRoom.Status.VACANT)
        for room in booking.rooms.select_related("room_type__hotel"):
            reconcile_daily_inventory_for_room_type(room.room_type, booking.check_in, booking.check_out)
    HotelOTABookingAction.objects.create(booking=booking, status=status, previous_status=previous_status,
        note=booking.hotel_ota_note, release_inventory=release, actor_id=str(actor_id or ""))
    return booking
