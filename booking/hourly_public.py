"""Shared eligibility for public hourly discovery, search and new bookings."""
from django.db.models import Exists, OuterRef
from booking.models import Hotel, HourlyPackageRoomType, PhysicalRoom

PUBLIC_HOTEL_PACKAGES = [Hotel.Package.OTA, Hotel.Package.OTA_PMS]


def public_hourly_enabled(hotel):
    return hotel.is_active and hotel.package in PUBLIC_HOTEL_PACKAGES and hotel.public_booking_enabled


def configured_links(*, public=True):
    rooms = PhysicalRoom.objects.filter(room_type_id=OuterRef('room_type_id'), is_active=True,
        hourly_config__is_active=True)
    links = HourlyPackageRoomType.objects.filter(package__is_active=True, package__hotel__is_active=True,
        room_type__core_active=True).filter(Exists(rooms))
    if public:
        links = links.filter(package__hotel__package__in=PUBLIC_HOTEL_PACKAGES)
    return links.select_related('package__hotel', 'room_type__hotel').prefetch_related('package__rates').order_by('package__hotel_id', 'room_type_id')
