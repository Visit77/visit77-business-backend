from rest_framework.views import APIView
from rest_framework.exceptions import NotFound, ValidationError
from booking.models import RoomType
from booking.permissions import HasBookingAdminKey
from config.response_formatter import success


class CoreRoomTypeRatePlansView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def get(self, request, core_room_type_id):
        from booking.views import RoomBoardView
        business_id = getattr(request, 'booking_core_business_id', None)
        if not business_id:
            raise ValidationError({'X-Booking-Business-ID': 'This header is required.'})
        room = RoomType.objects.filter(core_room_type_id=core_room_type_id,
            hotel__core_business_id=business_id, core_active=True).select_related('hotel').first()
        if not room:
            raise NotFound('Room type is not synced for this business.')
        plans = room.rate_plans.filter(is_active=True).select_related('room_type').order_by('-is_default', 'guest_market', 'id')
        board = RoomBoardView()
        return success({'core_room_type_id': room.core_room_type_id, 'core_business_id': business_id,
            'booking_room_type_id': room.pk,
            'rate_plans': [board.serialize_room_board_rate_plan(plan) for plan in plans]})
