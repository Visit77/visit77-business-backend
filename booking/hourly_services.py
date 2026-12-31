from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
import uuid
from django.db import transaction
from django.conf import settings
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from booking.models import (Booking, BookingRoom, Hotel, HourlyPackage, HourlyRate, HourlyStay,
    HourlyReservation, HourlyPackageRoomType, PhysicalRoom, PhysicalRoomBlock, RoomAssignment, Invoice, Guest)

LIVE = ['pending_payment', 'waiting_payment', 'confirmed', 'checked_in']


def session_display_fields(start, end, hotel):
    zone = ZoneInfo(hotel.timezone)
    local_start, local_end = start.astimezone(zone), end.astimezone(zone)
    return {'check_in_date': local_start.date().isoformat(),
            'start_time': local_start.strftime('%H:%M:%S'),
            'end_time': local_end.strftime('%H:%M:%S')}


def live_stays():
    return HourlyStay.objects.filter(
        Q(booking__status__in=['confirmed', 'checked_in', 'checked_out']) |
        Q(booking__status__in=Booking.PAYMENT_PENDING_STATUSES, booking__hold_expires_at__gt=timezone.now())
    )


def overnight_interval(hotel, check_in, check_out):
    tz = ZoneInfo(hotel.timezone)
    return (datetime.combine(check_in, hotel.check_in_time, tzinfo=tz),
            datetime.combine(check_out, hotel.check_out_time, tzinfo=tz))


def overlapping_hourly_room_ids(hotel, start, end):
    return HourlyReservation.objects.filter(
        stay__in=live_stays().filter(start_at__lt=end).filter(Q(blocked_until__gt=start) | Q(booking__status='checked_in', end_at__lt=timezone.now())),
        physical_room__hotel=hotel,
    ).values_list('physical_room_id', flat=True)


def overnight_hourly_room_ids(hotel, check_in, check_out):
    start, end = overnight_interval(hotel, check_in, check_out)
    return overlapping_hourly_room_ids(hotel, start, end)


def assert_overnight_room_free(room, booking):
    if room.pk in overnight_hourly_room_ids(room.hotel, booking.check_in, booking.check_out):
        raise ValidationError('This physical room has an overlapping hourly stay or cleaning buffer.')


def available_rooms(room_type, start, end, *, lock=False, exclude_stay=None):
    hotel = room_type.hotel
    rooms = PhysicalRoom.objects.filter(hotel=hotel, room_type=room_type, is_active=True,
        hourly_config__is_active=True).exclude(status__in=['out_of_service', 'cleaning', 'occupied']).order_by('id')
    if lock:
        rooms = rooms.select_for_update()
    # Acquire room locks before reading conflicts, so concurrent assignments cannot slip in.
    rooms = list(rooms)
    overlaps = live_stays().filter(start_at__lt=end).filter(Q(blocked_until__gt=start) | Q(booking__status='checked_in', end_at__lt=timezone.now()))
    if exclude_stay is not None:
        overlaps = overlaps.exclude(pk=exclude_stay.pk)
    blocked = set(HourlyReservation.objects.filter(stay__in=overlaps, physical_room__hotel=hotel).values_list('physical_room_id', flat=True))
    blocked.update(PhysicalRoomBlock.objects.filter(physical_room__room_type=room_type, is_active=True,
        start_date__lte=end.astimezone(ZoneInfo(hotel.timezone)).date(),
        end_date__gte=start.astimezone(ZoneInfo(hotel.timezone)).date()).values_list('physical_room_id', flat=True))
    from booking.models import HourlyClosure
    blocked.update(HourlyClosure.objects.filter(physical_room__room_type=room_type, is_active=True,
        start_at__lt=end).filter(Q(end_at__isnull=True) | Q(end_at__gt=start)).values_list('physical_room_id', flat=True))
    # Existing OTA/PMS reservations use hotel-local check-in/check-out times.
    unassigned = 0
    for br in BookingRoom.objects.filter(room_type=room_type, booking__status__in=LIVE, booking__inventory_mode='physical_room',
            booking__hotel_ota_inventory_released=False).select_related('booking').prefetch_related('assignments'):
        booking = br.booking
        if booking.status in Booking.PAYMENT_PENDING_STATUSES and booking.hold_expires_at and booking.hold_expires_at <= timezone.now():
            continue
        a, b = overnight_interval(hotel, booking.check_in, booking.check_out)
        if a < end and start < b:
            assignments = [x.physical_room_id for x in br.assignments.all() if x.released_at is None]
            blocked.update(assignments)
            unassigned += max(br.quantity - len(assignments), 0)
    result = [r for r in rooms if r.pk not in blocked]
    # Preserve room capacity for overnight bookings awaiting physical assignment.
    return result, unassigned


def quote(data, *, lock=False):
    if data.get('rooms'):
        return quote_many(data, lock=lock)
    try:
        package = HourlyPackage.objects.select_related('hotel').get(pk=data['package_id'], hotel_id=data['hotel_id'],
            is_active=True, hotel__is_active=True)
        room_type = package.room_type_links.select_related('room_type__hotel').get(room_type_id=data['room_type_id']).room_type
    except (HourlyPackage.DoesNotExist, HourlyPackageRoomType.DoesNotExist):
        raise ValidationError('Selected hourly package or room type is unavailable.')
    if not room_type.core_active:
        raise ValidationError('Room type is inactive.')
    kind = data['rate_type']
    rates = package.rates.filter(kind=kind)
    if kind == 'hourly':
        if not data.get('hourly_rate_id') or not data.get('duration_hours'):
            raise ValidationError('hourly_rate_id and duration_hours are required for hourly stays.')
        rates = rates.filter(pk=data['hourly_rate_id'])
    rate = rates.first()
    if not rate:
        raise ValidationError('Selected rate is unavailable.')
    return quote_for_rate(data, package, rate, room_type, lock=lock)


def rate_terms(data, package, rate):
    kind = rate.kind
    start = data['start_at'].astimezone(ZoneInfo(package.hotel.timezone))
    now = data.get('_quote_now', timezone.now()).astimezone(start.tzinfo)
    if kind == 'day':
        session_start = datetime.combine(start.date(), rate.start_time, tzinfo=start.tzinfo)
        session_end = datetime.combine(start.date(), rate.end_time, tzinfo=start.tzinfo)
        if session_end <= session_start or start < session_start or start >= session_end:
            raise ValidationError('Day stay must start inside the configured session.')
        if start.date() < now.date() or now >= session_end:
            raise ValidationError('The day-stay session has ended.')
        # A still-running day session can be purchased for its remaining time.
        start = max(start, now)
    elif kind == 'hourly':
        if start.second or start.microsecond:
            raise ValidationError('start_at must use minute precision.')
        current_minute = now.replace(second=0, microsecond=0)
        if start == current_minute and data.get('_allow_book_now', True):
            # Give checkout at least five full minutes, rounding up to a minute.
            earliest = now + timedelta(minutes=5)
            start = earliest.replace(second=0, microsecond=0)
            if start < earliest:
                start += timedelta(minutes=1)
        elif start <= now:
            raise ValidationError('The selected start time has passed. Refresh availability and estimate.')
    elif start < now or start.second or start.microsecond:
        raise ValidationError('start_at must be a future datetime with minute precision.')
    if kind == 'hourly':
        duration = data['duration_hours']
        price = next((Decimal(str(x['price'])) for x in rate.prices if x['hours'] == duration), None)
        if price is None:
            raise ValidationError('This duration is not offered.')
        end = start + timedelta(hours=duration)
        if not rate.available_24_hours:
            window_start = datetime.combine(start.date(), rate.start_time, tzinfo=start.tzinfo)
            if rate.end_time <= rate.start_time and start.time().replace(tzinfo=None) < rate.end_time:
                window_start -= timedelta(days=1)
            window_end = datetime.combine(window_start.date(), rate.end_time, tzinfo=start.tzinfo)
            if window_end <= window_start:
                window_end += timedelta(days=1)
            if start < window_start or end > window_end:
                raise ValidationError('The complete stay must fit inside the selected hourly window.')
    else:
        if kind != 'day' and start.time().replace(tzinfo=None) != rate.start_time:
            raise ValidationError(f'{kind} stay starts at {rate.start_time:%H:%M}.')
        end = datetime.combine(start.date(), rate.end_time, tzinfo=start.tzinfo)
        if end <= start:
            end += timedelta(days=1)
        price = rate.price
    blocked_until = end + timedelta(minutes=package.cleaning_minutes)
    return start, end, price, blocked_until


def quote_for_rate(data, package, rate, room_type, *, lock=False, inventory=None):
    start, end, price, blocked_until = rate_terms(data, package, rate)
    kind = rate.kind
    rooms, unassigned = (inventory or available_rooms)(room_type, start, blocked_until, lock=lock)
    capacity = max(len(rooms) - unassigned, 0)
    requested = data.get('physical_room_ids')
    if requested and (len(set(requested)) != data['quantity'] or not set(requested).issubset({r.pk for r in rooms})):
        raise ValidationError('physical_room_ids must be unique, available, and match quantity.')
    if data['quantity'] > capacity:
        raise ValidationError({'quantity': f'Only {capacity} rooms are available for this interval.'})
    selected = [r for r in rooms if not requested or r.pk in requested][:data['quantity']]
    payload = {'hotel_id': package.hotel_id, 'core_business_id': package.hotel.core_business_id, 'package_id': package.pk, 'room_type_id': room_type.pk,
        'rate_type': kind, 'hourly_rate_id': rate.pk if kind == 'hourly' else None,
        'start_at': start.isoformat(), 'end_at': end.isoformat(), 'blocked_until': blocked_until.isoformat(),
        'duration_hours': (end - start).total_seconds() / 3600, 'quantity': data['quantity'],
        'available_room_count': capacity, 'cleaning_minutes': package.cleaning_minutes, 'currency': rate.currency, 'unit_price': price,
        'room_total': price * data['quantity'], 'tax_total': Decimal('0'),
        'grand_total': price * data['quantity'], 'breakfast_included': rate.breakfast_included,
        'refundable': False, 'cancellation_policy': {'type': 'non_refundable', 'label': 'Non-refundable'}}
    from booking.hourly_booking_pricing import room_description, price_summary
    payload.update(session_display_fields(start, end, package.hotel))
    payload['description'] = room_description(room_type, payload)
    payload['room_type_name'] = room_type.name
    payload.update(price_summary(package.hotel, [payload], guest_count=len(data.get('guests') or []) or 1))
    return payload, package, rate, room_type, selected


def quote_many(data, *, lock=False):
    from booking.hourly_booking_pricing import price_summary
    if len({row['room_type_id'] for row in data['rooms']}) != len(data['rooms']):
        raise ValidationError({'rooms':'Combine duplicate room types using quantity.'})
    selections=[]
    data=dict(data, _quote_now=data.get('_quote_now') or timezone.now())
    for row in data['rooms']:
        selection={key:value for key,value in data.items() if key not in ('rooms','quantity')}
        selection.update(row)
        selections.append(quote(selection,lock=lock))
    first=selections[0]
    currencies={result[0]['currency'] for result in selections}
    intervals={(result[0]['start_at'],result[0]['end_at']) for result in selections}
    # One booking is checked in/out together, so selections share a session.
    if len(currencies)!=1 or len(intervals)!=1:
        raise ValidationError({'rooms':'All rooms must use the same currency and stay start/end times.'})
    rows=[result[0] for result in selections]
    payload=dict(first[0])
    payload['rooms']=rows
    payload.update(price_summary(first[1].hotel,rows,guest_count=len(data.get('guests') or []) or 1))
    payload['blocked_until']=max(row['blocked_until'] for row in rows)
    payload['cleaning_minutes']=max(row['cleaning_minutes'] for row in rows)
    # All rooms remain reserved through the aggregate cleaning deadline.
    # Recheck shorter-buffer packages so the shared deadline cannot hide conflicts.
    for index, result in enumerate(selections):
        if result[0]['blocked_until'] == payload['blocked_until']:
            continue
        candidates, unassigned = available_rooms(result[3],
            datetime.fromisoformat(payload['start_at']),
            datetime.fromisoformat(payload['blocked_until']), lock=lock)
        row = data['rooms'][index]
        requested = row.get('physical_room_ids')
        if len(candidates) - unassigned < row['quantity']:
            raise ValidationError({'rooms': 'Insufficient rooms through the shared cleaning deadline.'})
        if requested and not set(requested).issubset({room.pk for room in candidates}):
            raise ValidationError({'rooms': 'Selected rooms conflict with the shared cleaning deadline.'})
        selections[index] = (*result[:4],
            [room for room in candidates if not requested or room.pk in requested][:row['quantity']])
    selected=[room for result in selections for room in result[4]]
    if len({room.pk for room in selected})!=len(selected):
        raise ValidationError({'rooms':'A physical room cannot be selected more than once.'})
    return payload,first[1],first[2],first[3],selected


@transaction.atomic
def create_stay(data, idempotency_key=None):
    from django.shortcuts import get_object_or_404
    hotel = get_object_or_404(Hotel.objects.select_for_update(), pk=data['hotel_id'], is_active=True)
    if idempotency_key:
        existing = HourlyStay.objects.filter(booking__hotel=hotel, booking__idempotency_key=idempotency_key).first()
        if existing:
            return existing, False
    # A created booking must use the future start returned by search/estimate.
    # Never silently move a stale confirmed selection during checkout.
    payload, package, rate, room_type, rooms = quote(dict(data, _allow_book_now=False), lock=True)
    start, end = datetime.fromisoformat(payload['start_at']), datetime.fromisoformat(payload['end_at'])
    local_start = start.astimezone(ZoneInfo(hotel.timezone)).date()
    local_end = end.astimezone(ZoneInfo(hotel.timezone)).date()
    booking = Booking.objects.create(hotel=hotel, source='hourly', inventory_mode='physical_room',
        reference='HR-' + uuid.uuid4().hex[:20], check_in=local_start,
        check_out=max(local_end, local_start + timedelta(days=1)), currency=rate.currency,
        contact_name=data['contact_name'], contact_phone=data['contact_phone'], contact_email=data.get('contact_email', ''),
        special_request=data.get('special_request', ''), cancellation_policy_snapshot={'type': 'non_refundable', 'refundable': False},
        room_total=payload['room_total'], service_charge_total=payload['service_charge_total'],
        tax_total=payload['tax_total'], invoice_charge_snapshot=payload['invoice_charges'], grand_total=payload['grand_total'],
        hold_expires_at=min(timezone.now() + timedelta(minutes=settings.BOOKING_HOLD_MINUTES),
                            end if rate.kind == 'day' and start <= timezone.now() else start), idempotency_key=idempotency_key)
    import json
    from django.core.serializers.json import DjangoJSONEncoder
    snapshot = json.loads(json.dumps(payload, cls=DjangoJSONEncoder))
    stay = HourlyStay.objects.create(booking=booking, package=package, rate=rate, room_type=room_type,
        start_at=start, end_at=end, blocked_until=datetime.fromisoformat(payload['blocked_until']),
        quantity=payload['quantity'], rate_snapshot=snapshot)
    HourlyReservation.objects.bulk_create([HourlyReservation(stay=stay, physical_room=r) for r in rooms])
    from booking.services import resolve_guest_profile, create_invoice
    guests = data.get('guests') or [{'name': booking.contact_name, 'phone': booking.contact_phone,
        'email': booking.contact_email, 'is_primary': True}]
    Guest.objects.bulk_create([Guest(booking=booking, profile=resolve_guest_profile(hotel, guest), **guest)
        for guest in guests])
    from booking.hourly_booking_pricing import room_charge_description
    lines=[]
    for row in payload.get('rooms') or [payload]:
        lines.append({'description':row['description'],'quantity':row['quantity'],'unit_price':row['unit_price'],
            'metadata':{'line_type':'room','room_type_id':row['room_type_id'],'room_type_name':row['room_type_name'],
                        'rate_type':row['rate_type'],'start_at':row['start_at'],'end_at':row['end_at'],
                        'duration_hours':row['duration_hours'],'nights':1,
                        'display_title':row['room_type_name'],
                        'display_description':room_charge_description(row)}})
    invoice=create_invoice(booking, Invoice.Type.ROOM_BOOKING,lines,tax_total=payload['tax_total'],
        charge_scope=Invoice.ChargeScope.OTA,charge_snapshot=payload['invoice_charges'],note='Hourly stay')
    if invoice.total != booking.grand_total:
        raise ValidationError('Hourly invoice total does not match the estimate.')
    return stay, True


def kind_label(kind):
    return {'day': 'Day stay', 'night': 'Night stay', 'hourly': 'Hourly'}.get(kind, kind)


def stay_payload(stay, *, public=False, include_invoices=False):
    b = stay.booking
    if b.status in Booking.PAYMENT_PENDING_STATUSES and b.hold_expires_at and b.hold_expires_at <= timezone.now():
        expire_hourly_booking(b)
        b.refresh_from_db()
    from booking.serializers import GuestSerializer
    guests = b.guests.all()
    if 'guests' not in getattr(b, '_prefetched_objects_cache', {}):
        guests = guests.prefetch_related('identity_documents')
    guest_data = GuestSerializer(sorted(guests, key=lambda guest: guest.pk), many=True).data
    data = {'id': str(b.pk), 'booking_code': b.booking_code, 'public_token': str(b.public_token),
        'hotel_id': b.hotel_id, 'core_business_id': b.hotel.core_business_id, 'package_id': stay.package_id, 'room_type_id': stay.room_type_id,
        'room_type_name': stay.room_type.name, 'rate_type': stay.rate_snapshot['rate_type'],
        'start_at': stay.start_at, 'end_at': stay.end_at, 'blocked_until': stay.blocked_until,
        'quantity': stay.quantity, 'status': b.status, 'hold_expires_at': b.hold_expires_at,
        'currency': b.currency, 'room_total': b.room_total, 'grand_total': b.grand_total,
        'amount_paid': b.amount_paid, 'contact_name': b.contact_name, 'contact_phone': b.contact_phone,
        'contact_email': b.contact_email, 'breakfast_included': stay.rate_snapshot['breakfast_included'],
        'created_at': b.created_at, 'refundable': False,
        'cancellation_policy': {'type': 'non_refundable', 'label': 'Non-refundable'},
        'guest_count': len(guest_data), 'guests': guest_data}
    data.update(session_display_fields(stay.start_at, stay.end_at, b.hotel))
    data.update({key:stay.rate_snapshot.get(key) for key in ('service_charge_total','tax_total','invoice_charges','summary_items','summary_text')})
    data['booking_rooms']=stay.rate_snapshot.get('rooms') or [dict(stay.rate_snapshot, rooms=None)]
    if public and stay.rate_snapshot.get('rooms'):
        data['rooms']=stay.rate_snapshot['rooms']
    if include_invoices:
        from booking.serializers import InvoiceSerializer
        data['invoices']=InvoiceSerializer(b.invoices.all().prefetch_related('lines','receipts'),many=True).data
    if not public:
        data['rooms'] = [{'id': r.physical_room_id, 'room_number': r.physical_room.room_number}
            for r in stay.reservations.select_related('physical_room')]
    return data


def assert_overnight_capacity(room_type, check_in, check_out, quantity, source, exclude_booking_id=None):
    """Protect unassigned OTA/PMS holds as well as explicitly assigned rooms."""
    blocked_ids = set(overnight_hourly_room_ids(room_type.hotel, check_in, check_out))
    if not blocked_ids:
        return
    rooms = room_type.physical_rooms.filter(is_active=True).exclude(status__in=['cleaning', 'out_of_service'])
    if source == 'ota':
        rooms = rooms.filter(ota_enabled=True, ota_sale_open=True)
    if not rooms.filter(pk__in=blocked_ids).exists():
        return
    capacity = rooms.exclude(pk__in=blocked_ids).count()
    existing = BookingRoom.objects.filter(room_type=room_type, booking__status__in=LIVE,
        booking__inventory_mode='physical_room', booking__hotel_ota_inventory_released=False,
        booking__check_in__lt=check_out, booking__check_out__gt=check_in)
    if exclude_booking_id:
        existing = existing.exclude(booking_id=exclude_booking_id)
    existing = existing.aggregate(n=Sum('quantity'))['n'] or 0
    if quantity + existing > capacity:
        raise ValidationError({'rooms': 'Physical room capacity is committed to overlapping hourly/overnight stays.'})


@transaction.atomic
def restore_hourly_hold(booking):
    """Verified late payments may reserve again, but cannot displace another stay."""
    Hotel.objects.select_for_update().get(pk=booking.hotel_id)
    stay = booking.hourly_stay
    if stay.start_at <= timezone.now():
        raise ValidationError('Hourly stay start has passed; payment requires manual reconciliation.')
    allocations=[]
    rows=stay.rate_snapshot.get('rooms') or [dict(stay.rate_snapshot,room_type_id=stay.room_type_id,quantity=stay.quantity)]
    from booking.models import RoomType
    for row in sorted(rows,key=lambda row:row['room_type_id']):
        room_type=RoomType.objects.get(pk=row['room_type_id'],hotel=booking.hotel)
        rooms, unassigned = available_rooms(room_type, stay.start_at, stay.blocked_until, lock=True, exclude_stay=stay)
        if len(rooms) - unassigned < row['quantity']:
            raise ValidationError('Hourly rooms are no longer available; payment requires manual reconciliation.')
        allocations.extend(rooms[:row['quantity']])
    stay.reservations.all().delete()
    HourlyReservation.objects.bulk_create([HourlyReservation(stay=stay,physical_room=room) for room in allocations])
    booking.status = Booking.Status.WAITING_PAYMENT
    booking.hold_expires_at = min(timezone.now() + timedelta(minutes=settings.BOOKING_HOLD_MINUTES), stay.start_at)
    booking.save(update_fields=['status', 'hold_expires_at', 'updated_at'])


def notify(booking, event):
    from booking.models import HourlyNotification
    if booking.source == 'hourly' and event == 'new_booking' and booking.status == Booking.Status.CONFIRMED:
        HourlyNotification.objects.get_or_create(booking=booking, event='new_booking')


@transaction.atomic
def expire_hourly_booking(booking):
    booking = Booking.objects.select_for_update().get(pk=booking.pk)
    if booking.status in Booking.PAYMENT_PENDING_STATUSES and booking.hold_expires_at and booking.hold_expires_at <= timezone.now():
        booking.status = Booking.Status.EXPIRED
        booking.save(update_fields=['status', 'updated_at'])
        notify(booking, 'expired')
