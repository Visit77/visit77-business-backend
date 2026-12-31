"""Read-only kind/date availability search, independent of overnight rate plans."""
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from booking.models import (Booking, BookingRoom, HourlyPackageRoomType, HourlyReservation,
    PhysicalRoom, PhysicalRoomBlock, HourlyClosure)
from booking.hourly_public import configured_links, public_hourly_enabled
from booking.hourly_services import LIVE, live_stays, overnight_interval, rate_terms, quote_for_rate
from booking.hourly_serializers import RateSerializer
from booking.room_beds import snapshot_bed_type
from booking.room_views import snapshot_room_views


class SearchInventory:
    """Load physical commitments once for the entire search, then evaluate intervals."""
    def __init__(self, candidates):
        self.now = timezone.now()
        self.rooms = defaultdict(list)
        self.hourly = defaultdict(list)
        self.blocks = defaultdict(list)
        self.closures = defaultdict(list)
        self.overnight = defaultdict(list)
        type_ids = {entry[0].room_type_id for entry in candidates}
        first = min(entry[3][0] for entry in candidates)
        last = max(entry[3][3] for entry in candidates)
        rooms = list(PhysicalRoom.objects.filter(room_type_id__in=type_ids, is_active=True,
            hourly_config__is_active=True).exclude(status__in=['out_of_service', 'cleaning', 'occupied']).order_by('id'))
        for room in rooms:
            self.rooms[room.room_type_id].append(room)
        ids = [room.pk for room in rooms]
        commitments = live_stays().filter(start_at__lt=last).filter(
            Q(blocked_until__gt=first) | Q(booking__status='checked_in', end_at__lt=self.now))
        for reservation in HourlyReservation.objects.filter(physical_room_id__in=ids, stay__in=commitments).select_related('stay__booking'):
            self.hourly[reservation.physical_room_id].append(reservation.stay)
        for block in PhysicalRoomBlock.objects.filter(physical_room_id__in=ids, is_active=True):
            self.blocks[block.physical_room_id].append(block)
        for closure in HourlyClosure.objects.filter(physical_room_id__in=ids, is_active=True, start_at__lt=last).filter(Q(end_at__isnull=True) | Q(end_at__gt=first)):
            self.closures[closure.physical_room_id].append(closure)
        # Date bounds are deliberately broad for hotel-local timezone differences.
        booked = BookingRoom.objects.filter(room_type_id__in=type_ids, booking__status__in=LIVE,
            booking__inventory_mode='physical_room', booking__hotel_ota_inventory_released=False,
            booking__check_in__lte=last.date()+timedelta(days=1),
            booking__check_out__gte=first.date()-timedelta(days=1)).select_related('booking').prefetch_related('assignments')
        for room in booked:
            self.overnight[room.room_type_id].append(room)

    def available_rooms(self, room_type, start, end, *, lock=False):
        if lock:
            raise ValueError('Search snapshots cannot reserve rooms.')
        rooms = self.rooms[room_type.pk]
        tz = ZoneInfo(room_type.hotel.timezone)
        a, b = start.astimezone(tz).date(), end.astimezone(tz).date()
        blocked = set()
        for room in rooms:
            if any(s.start_at < end and (s.blocked_until > start or (s.booking.status == 'checked_in' and s.end_at < self.now)) for s in self.hourly[room.pk]):
                blocked.add(room.pk)
            if any(block.start_date <= b and block.end_date >= a for block in self.blocks[room.pk]):
                blocked.add(room.pk)
            if any(c.start_at < end and (c.end_at is None or c.end_at > start) for c in self.closures[room.pk]):
                blocked.add(room.pk)
        unassigned = 0
        for booked in self.overnight[room_type.pk]:
            booking = booked.booking
            if booking.status in Booking.PAYMENT_PENDING_STATUSES and booking.hold_expires_at and booking.hold_expires_at <= self.now:
                continue
            arrival, departure = overnight_interval(room_type.hotel, booking.check_in, booking.check_out)
            if arrival < end and start < departure:
                assignments = [r.physical_room_id for r in booked.assignments.all() if r.released_at is None]
                blocked.update(assignments)
                unassigned += max(booked.quantity - len(assignments), 0)
        return [room for room in rooms if room.pk not in blocked], unassigned


def search(data, *, public=True):
    links = configured_links(public=public)
    if data.get('hotel_id'):
        links = links.filter(package__hotel_id=data['hotel_id'])
    if data.get('core_business_ids'):
        links = links.filter(package__hotel__core_business_id__in=data['core_business_ids'])
    if data.get('q'):
        links = links.filter(Q(package__hotel__name__icontains=data['q']) | Q(package__hotel__address__icontains=data['q']))
    candidates = []
    search_now = timezone.now()
    for link in links:
        package, room_type = link.package, link.room_type
        hotel = package.hotel
        if public and not public_hourly_enabled(hotel):
            continue
        for rate in package.rates.all():
            if rate.kind != data['kind']:
                continue
            start_time = data['start_time'] if rate.kind == 'hourly' else rate.start_time
            if start_time is None or (rate.kind != 'hourly' and (rate.end_time is None or rate.price is None)):
                continue
            start = datetime.combine(data['date'], start_time, tzinfo=ZoneInfo(hotel.timezone))
            selection = {'hotel_id': hotel.pk, 'package_id': package.pk, 'room_type_id': room_type.pk,
                'rate_type': rate.kind, 'start_at': start, 'quantity': data['quantity']}
            durations = sorted({item['hours'] for item in rate.prices
                                if item['hours'] >= data['duration_hours']}) if rate.kind == 'hourly' else [None]
            for duration in durations:
                candidate = dict(selection)
                if rate.kind == 'hourly':
                    candidate.update(hourly_rate_id=rate.pk, duration_hours=duration)
                try:
                    terms = rate_terms(dict(candidate, _quote_now=search_now), package, rate)
                except ValidationError:
                    continue
                candidate['start_at'] = terms[0]
                candidates.append((link, rate, candidate, terms))
    # Choose the shortest bookable match before price, independently of package order.
    candidates.sort(key=lambda entry: (entry[2].get('duration_hours', 0), entry[3][2], entry[0].pk, entry[1].pk))
    if not candidates:
        return []
    inventory = SearchInventory(candidates)
    results = {}
    seen = set()
    for link, rate, selection, _ in candidates:
        if link.room_type_id in seen:
            continue
        package, rt = link.package, link.room_type
        try:
            offer = quote_for_rate(selection, package, rate, rt, inventory=inventory.available_rooms)[0]
        except ValidationError:
            continue
        hotel = package.hotel
        if hotel.pk not in results:
            results[hotel.pk] = {'id': hotel.pk, 'core_business_id': hotel.core_business_id,
                'name': hotel.name, 'cover_image_url': hotel.cover_image_url, 'address': hotel.address,
                'timezone': hotel.timezone, 'package': hotel.package, 'room_types': []}
        matched_rate = dict(RateSerializer(rate).data)
        if rate.kind == 'hourly':
            matched_rate['prices'] = [item for item in matched_rate['prices']
                                      if item['hours'] == selection['duration_hours']]
        matched_rates = {'day': None, 'night': None, 'hourly': None}
        matched_rates[rate.kind] = [matched_rate] if rate.kind == 'hourly' else matched_rate
        snapshot = rt.core_snapshot or {}
        booking_selection = dict(selection, start_at=selection['start_at'].isoformat())
        results[hotel.pk]['room_types'].append({
            'id': rt.pk, 'core_room_type_id': rt.core_room_type_id, 'name': rt.name,
            'description': rt.description, 'cover_image_url': rt.cover_image_url,
            'photos': snapshot.get('photos') or [], 'bed_type': snapshot_bed_type(snapshot),
            'beds': snapshot.get('beds') or [], 'room_views': snapshot_room_views(snapshot),
            'amenities': snapshot.get('amenities') or [], 'facilities': snapshot.get('facilities') or [],
            'size_sqft': snapshot.get('size_sqft'), 'room_area': snapshot.get('room_area'),
            'area_unit': snapshot.get('area_unit'), 'max_adults': rt.max_adults,
            'max_children': rt.max_children, 'max_occupancy': rt.max_occupancy,
            'package_id': package.pk, 'package_name': package.name,
            'refundable': False, 'cancellation_policy': {'type': 'non_refundable', 'label': 'Non-refundable'},
            'available_rooms': offer['available_room_count'], 'matched_rate_id': rate.pk,
            'selected_offer': {('available_rooms' if key == 'available_room_count' else key): value for key, value in offer.items()}, 'booking_selection': booking_selection,
            'rates': matched_rates,
        })
        seen.add(rt.pk)
    for hotel in results.values():
        minima = {}
        nearest_duration = min(room['selected_offer']['duration_hours'] for room in hotel['room_types'])
        for room in hotel['room_types']:
            offer = room['selected_offer']
            if data['kind'] == 'hourly' and offer['duration_hours'] != nearest_duration:
                continue
            currency, amount = offer['currency'], offer['unit_price']
            minima[currency] = min(minima.get(currency, amount), amount)
        hotel['from_prices'] = [{'currency': currency, 'price': price} for currency, price in sorted(minima.items())]
    hotels = list(results.values())
    if data['kind'] == 'hourly':
        for hotel in hotels:
            hotel['room_types'].sort(key=lambda room: (room['selected_offer']['duration_hours'], room['selected_offer']['unit_price'], room['id']))
        hotels.sort(key=lambda hotel: (hotel['room_types'][0]['selected_offer']['duration_hours'], hotel['room_types'][0]['selected_offer']['unit_price'], hotel['id']))
    return hotels
