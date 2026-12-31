"""Read-only Hourly Room tab for ordinary PMS room management."""
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.views import APIView
from booking.models import Hotel, PhysicalRoom
from booking.permissions import HasBookingAdminKey
from booking.floor_ordering import floor_sort_key
from config.response_formatter import success


class PMSHourlyRoomsView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True
    http_method_names = ['get', 'head', 'options']

    def get(self, request):
        business_id = getattr(request, 'booking_core_business_id', None)
        if not business_id:
            raise ValidationError({'core_business_id': 'X-Booking-Business-ID is required.'})
        hotel = get_object_or_404(Hotel, core_business_id=business_id, is_active=True)
        rooms = list(PhysicalRoom.objects.filter(hotel=hotel, is_active=True,
            hourly_config__is_active=True).select_related('room_type').order_by('building','room_number','id'))
        rooms.sort(key=lambda room: (room.building, floor_sort_key(room.floor), room.room_number, room.pk))
        rows = [{
            'id': room.pk,
            'core_physical_room_id': room.core_physical_room_id,
            'room_number': room.room_number,
            'building_id': room.core_building_id,
            'building': room.building,
            'floor_id': room.core_floor_id,
            'floor': room.floor,
            'room_type': {'id': room.room_type_id, 'core_room_type_id': room.room_type.core_room_type_id,
                          'name': room.room_type.name},
            'is_hourly': True,
            'is_read_only': True,
            'pms_actions_allowed': False,
        } for room in rooms]
        return success({'title': 'Hourly Room', 'hotel_id': hotel.pk, 'core_business_id': hotel.core_business_id,
            'is_read_only': True, 'total_rooms': len(rows), 'rooms': rows})
