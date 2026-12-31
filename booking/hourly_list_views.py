"""Business-scoped hourly room cards and OTA-compatible notification feeds."""
import json
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q
from django.db.models.functions import TruncDate
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from booking.hourly_services import session_display_fields
from booking.hourly_views import AdminHourlyView, success
from booking.models import Booking, HourlyNotification, HourlyReservation


VISIBLE_STATUSES = ['confirmed', 'checked_in', 'checked_out']


def pagination(request, queryset):
    limit = serializers.IntegerField(min_value=1, max_value=100).run_validation(request.query_params.get('limit', 20))
    offset = serializers.IntegerField(min_value=1).run_validation(request.query_params.get('offset', 1))
    count = queryset.count()
    start = (offset - 1) * limit
    return queryset[start:start + limit], {
        'count': count, 'limit': limit, 'offset': offset,
        'total_pages': (count + limit - 1) // limit,
        'has_next': offset * limit < count, 'has_previous': offset > 1,
    }


def date_filter(request, queryset, field, hotel):
    queryset = queryset.annotate(feed_date=TruncDate(field, tzinfo=ZoneInfo(hotel.timezone)))
    dates = {}
    for param, lookup in [('date', 'feed_date'), ('date_from', 'feed_date__gte'), ('date_to', 'feed_date__lte')]:
        if request.query_params.get(param):
            value = serializers.DateField().run_validation(request.query_params[param])
            dates[param] = value
            queryset = queryset.filter(**{lookup: value})
    if dates.get('date_from') and dates.get('date_to'):
        if dates['date_from'] > dates['date_to']:
            raise ValidationError({'date_to': 'Must be on or after date_from.'})
    return queryset


def guest_search(prefix, search):
    result = Q()
    for field in ('booking_code', 'contact_name', 'contact_phone', 'contact_email',
                  'guests__name', 'guests__phone', 'guests__email'):
        result |= Q(**{prefix + field + '__icontains': search})
    return result


def created_fields(value, hotel):
    local = timezone.localtime(value, ZoneInfo(hotel.timezone))
    today = timezone.localdate(timezone=ZoneInfo(hotel.timezone))
    days = max((today - local.date()).days, 0)
    return {'created_at': value, 'created_date': local.date().isoformat(),
            'created_time': local.strftime('%H:%M:%S'), 'created_days_ago': days,
            'created_label': 'Today' if days == 0 else 'Yesterday' if days == 1 else f'{days} days ago'}


def room_record(reservation):
    from booking.views import OTARoomSelectionView
    stay, room = reservation.stay, reservation.physical_room
    booking = stay.booking
    selection = next((row for row in stay.rate_snapshot.get('rooms', [])
                      if row['room_type_id'] == room.room_type_id), stay.rate_snapshot)
    price = Decimal(str(selection.get('unit_price', booking.room_total / stay.quantity)))
    guests = list(booking.guests.all())
    primary = next((guest for guest in guests if guest.is_primary), guests[0] if guests else None)
    return {
        'id': reservation.pk, 'hourly_reservation_id': reservation.pk,
        'physical_room_id': room.pk, 'core_physical_room_id': room.core_physical_room_id,
        'room_id': room.pk, 'room_number': room.room_number,
        'building_id': room.core_building_id, 'building': room.building,
        'floor_id': room.core_floor_id, 'floor': room.floor,
        **OTARoomSelectionView._room_card_details(room),
        'booking_id': str(booking.pk), 'booking_code': booking.booking_code,
        'booking_reference': booking.reference, 'booking_status': booking.status, 'source': booking.source,
        'rate_type': stay.rate_snapshot['rate_type'],
        'duration_hours': (stay.end_at - stay.start_at).total_seconds() / 3600,
        'start_at': stay.start_at, 'end_at': stay.end_at,
        **session_display_fields(stay.start_at, stay.end_at, booking.hotel),
        **created_fields(booking.created_at, booking.hotel),
        'quantity': 1, 'room_type_quantity': selection.get('quantity', stay.quantity), 'booking_quantity': stay.quantity,
        'amount': price, 'unit_price': price, 'currency': booking.currency,
        'stay_label': {'day': 'Day Stay', 'night': 'Night Stay', 'hourly': 'Hourly'}[stay.rate_snapshot['rate_type']],
        'booking_grand_total': booking.grand_total,
        'contact_name': booking.contact_name, 'contact_phone': booking.contact_phone,
        'guest': {'id': primary.pk if primary else None,
                  'name': primary.name if primary else booking.contact_name,
                  'phone': primary.phone if primary else booking.contact_phone},
        'detail_url': f'/api/v1/admin/hourly/bookings/{booking.pk}/',
    }


def reservation_queryset(hotel):
    return HourlyReservation.objects.filter(stay__booking__hotel=hotel, stay__booking__source='hourly').select_related(
        'stay__booking__hotel', 'stay__room_type', 'physical_room__room_type').prefetch_related('stay__booking__guests')


class HourlyBookingListView(AdminHourlyView):
    def get(self, request):
        hotel = self.hotel(request)
        queryset = reservation_queryset(hotel)
        status = request.query_params.get('status')
        if status:
            status = serializers.ChoiceField(choices=Booking.Status.choices).run_validation(status)
            queryset = queryset.filter(stay__booking__status=status)
        else:
            queryset = queryset.filter(stay__booking__status__in=VISIBLE_STATUSES)
        search = request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(guest_search('stay__booking__', search) |
                Q(physical_room__room_number__icontains=search) |
                Q(physical_room__room_type__name__icontains=search)).distinct()
        if request.query_params.get('rate_type'):
            kind = serializers.ChoiceField(choices=['day', 'night', 'hourly']).run_validation(request.query_params['rate_type'])
            queryset = queryset.filter(stay__rate_snapshot__rate_type=kind)
        queryset = date_filter(request, queryset, 'stay__start_at', hotel).order_by('-stay__start_at', '-id')
        page, counts = pagination(request, queryset)
        records = [room_record(item) for item in page]
        return success({'inventory_mode': 'physical_room', 'timezone': hotel.timezone,
                        'ordering': '-start_at', **counts, 'returned_count': len(records), 'rooms': records})


class HourlyNotificationListView(AdminHourlyView):
    def get(self, request):
        hotel = self.hotel(request)
        queryset = HourlyNotification.objects.filter(booking__hotel=hotel, booking__source='hourly',
            booking__status__in=VISIBLE_STATUSES, event='new_booking', is_deleted=False).select_related(
                'booking__hotel', 'booking__hourly_stay').prefetch_related(
                    'booking__hourly_stay__reservations__physical_room__room_type', 'booking__guests')
        categories = {'bookings': ['new_booking'], 'updated': ['check_in', 'check_out', 'payment_received'],
                      'cancelled': ['canceled'], 'payments': ['payment_received']}
        category = request.query_params.get('category', 'hourly')
        if category in categories:
            queryset = queryset.filter(event__in=categories[category])
        elif category != 'hourly':
            raise ValidationError({'category': 'Use hourly, bookings, updated, cancelled, or payments.'})
        search = request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(guest_search('booking__', search) |
                Q(booking__hourly_stay__reservations__physical_room__room_number__icontains=search) |
                Q(booking__hourly_stay__reservations__physical_room__room_type__name__icontains=search)).distinct()
        queryset = date_filter(request, queryset, 'created_at', hotel)
        unread_count = queryset.filter(read_at__isnull=True).count()
        today = timezone.localdate(timezone=ZoneInfo(hotel.timezone))
        today_unread_count = queryset.filter(read_at__isnull=True, feed_date=today).count()
        if 'read' in request.query_params:
            read = serializers.BooleanField().run_validation(request.query_params['read'])
            queryset = queryset.filter(read_at__isnull=not read)
        if 'unread' in request.query_params:
            unread = serializers.BooleanField().run_validation(request.query_params['unread'])
            queryset = queryset.filter(read_at__isnull=unread)
        page, counts = pagination(request, queryset.order_by('-created_at', '-id'))
        results = [self.serialize(item) for item in page]
        return success({**counts, 'timezone': hotel.timezone, 'unread_count': unread_count,
                        'today_unread_count': today_unread_count, 'returned_count': len(results), 'results': results})

    @staticmethod
    def serialize(notification):
        booking = notification.booking
        stay = booking.hourly_stay
        reservations = list(stay.reservations.all())
        # Reuse already-prefetched parent objects; do not query each reservation's stay again.
        for reservation in reservations:
            reservation.stay = stay
        payload = {'booking_id': str(booking.pk), 'booking_code': booking.booking_code,
            'status': booking.status, 'guest_name': booking.contact_name, 'guest_phone': booking.contact_phone,
            'quantity': stay.quantity, 'rate_type': stay.rate_snapshot['rate_type'],
            'duration_hours': (stay.end_at - stay.start_at).total_seconds() / 3600,
            'start_at': stay.start_at, 'end_at': stay.end_at,
            **session_display_fields(stay.start_at, stay.end_at, booking.hotel),
            'rooms': [room_record(reservation) for reservation in reservations],
            'detail_url': f'/api/v1/admin/hourly/bookings/{booking.pk}/'}
        labels = {'new_booking': 'New', 'payment_received': 'Payment received', 'canceled': 'Cancelled',
                  'check_in': 'Check-in', 'check_out': 'Check-out', 'expired': 'Expired'}
        return {'id': notification.pk, 'hotel_id': booking.hotel_id, 'business_id': booking.hotel.core_business_id,
            'booking_id': str(booking.pk), 'booking_code': booking.booking_code,
            'body': f'{labels.get(notification.event, notification.event)}: {booking.booking_code}',
            'event': notification.event, 'noti_type': 'hourly_booking' if notification.event == 'new_booking' else f'hourly_{notification.event}',
            'read': notification.read_at is not None, 'noted': notification.read_at is not None,
            'read_at': notification.read_at, 'image': None, 'from_user': None, 'to_user': None,
            'to_page': booking.hotel.core_business_id, 'blog': None,
            'payload': json.dumps(payload, cls=DjangoJSONEncoder), 'payload_data': payload,
            **created_fields(notification.created_at, booking.hotel),
            'created': notification.created_at, 'updated': notification.read_at or notification.created_at,
            'is_deleted': notification.is_deleted}


class HourlyNotificationStateView(AdminHourlyView):
    def post(self, request, pk):
        notification = get_object_or_404(HourlyNotification.objects.select_related('booking__hotel', 'booking__hourly_stay').prefetch_related(
            'booking__hourly_stay__reservations__physical_room__room_type', 'booking__guests'),
            pk=pk, booking__hotel=self.hotel(request), booking__source='hourly', is_deleted=False)
        read = serializers.BooleanField().run_validation(request.data.get('read', True))
        if (notification.read_at is not None) != read:
            notification.read_at = timezone.now() if read else None
            notification.save(update_fields=['read_at'])
        return success(HourlyNotificationListView.serialize(notification))

    def delete(self, request, pk):
        notification = get_object_or_404(HourlyNotification, pk=pk,
            booking__hotel=self.hotel(request), booking__source='hourly', is_deleted=False)
        notification.is_deleted = True
        notification.save(update_fields=['is_deleted'])
        return success({'deleted': True, 'id': notification.pk})
