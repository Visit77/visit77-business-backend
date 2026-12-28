from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied
from rest_framework.views import APIView
from booking.models import Booking
from booking.permissions import HasBookingAdminKey
from config.response_formatter import success


class BookingNotificationDeliveryView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    def get(self, request, booking_id):
        business_id = getattr(request, 'booking_core_business_id', None)
        if not business_id:
            raise PermissionDenied('X-Booking-Business-ID is required.')
        booking = get_object_or_404(Booking, pk=booking_id, hotel__core_business_id=business_id)
        rows = list(booking.notification_deliveries.order_by('channel', 'recipient_type').values(
            'id', 'channel', 'recipient_type', 'recipient', 'status', 'attempts', 'sent_at',
            'next_attempt_at', 'queued_until', 'lease_until', 'last_error', 'created_at', 'updated_at'))
        return success({'booking_id': str(booking.pk), 'booking_code': booking.booking_code,
            'tracking_started': bool(rows), 'count': len(rows), 'results': rows})
