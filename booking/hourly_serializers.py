from datetime import time
from decimal import Decimal
from rest_framework import serializers
from booking.serializers import RequestedGuestSerializer
from booking.models import (HourlyPackage, HourlyRate, HourlyClosure, PhysicalRoom)


def minutes(value):
    return value.hour * 60 + value.minute


def segments(start, end):
    a, b = minutes(start), minutes(end)
    return [(a, b)] if b > a else [(a, 1440), (0, b)]


def windows_overlap(a, b):
    return any(x < v and u < y for x, y in segments(a.start_time, a.end_time)
               for u, v in segments(b.start_time, b.end_time))


class PackageSerializer(serializers.ModelSerializer):
    room_types = serializers.SerializerMethodField()
    rates = serializers.SerializerMethodField()

    class Meta:
        model = HourlyPackage
        fields = ['id', 'name', 'is_active', 'cleaning_minutes', 'room_types', 'rates', 'created_at', 'updated_at']
        read_only_fields = ['name']

    def validate_cleaning_minutes(self, value):
        if value > 1440:
            raise serializers.ValidationError('Cleaning buffer cannot exceed 1440 minutes.')
        return value

    def get_room_types(self, obj):
        return [{'id': x.room_type_id, 'name': x.room_type.name} for x in obj.room_type_links.select_related('room_type')]

    def get_rates(self, obj):
        return RateSerializer(obj.rates.all(), many=True).data


class DurationPriceSerializer(serializers.Serializer):
    hours = serializers.IntegerField(min_value=1, max_value=6)
    price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('1'))


class RateSerializer(serializers.ModelSerializer):
    package_id = serializers.IntegerField(read_only=True)
    currency = serializers.ChoiceField(choices=['MMK'])
    refundable = serializers.BooleanField(read_only=True, default=False)
    prices = DurationPriceSerializer(many=True, required=False)

    class Meta:
        model = HourlyRate
        fields = ['id', 'package_id', 'kind', 'available_24_hours', 'start_time', 'end_time', 'currency', 'price', 'breakfast_included', 'prices', 'refundable']
        read_only_fields = ['kind']
        validators = []

    def validate(self, attrs):
        old = self.instance
        def val(key, default=None):
            return attrs.get(key, getattr(old, key, default))
        kind = self.context['kind']
        all_day = val('available_24_hours', False)
        start, end = val('start_time'), val('end_time')
        prices, price = val('prices', []), val('price')
        if all_day:
            if kind != 'hourly' or start is not None or end is not None:
                raise serializers.ValidationError('24-hour mode is only for hourly rates and requires null start_time/end_time.')
        elif not start or not end or start == end:
            raise serializers.ValidationError('A nonempty start_time/end_time window is required; use available_24_hours for all day.')
        for value in (start, end):
            if value and (value.second or value.microsecond):
                raise serializers.ValidationError('Times must use minute precision (HH:MM).')
        if kind == 'day' and end <= start:
            raise serializers.ValidationError('Day stay must end on the same day, after its start.')
        if kind == 'hourly':
            if price is not None or val('breakfast_included', False):
                raise serializers.ValidationError('Hourly rates use prices; breakfast is configured on night rates only.')
            if not prices or len({x['hours'] for x in prices}) != len(prices):
                raise serializers.ValidationError({'prices': 'Provide unique durations from 1 to 6 hours.'})
            hours = sorted(x['hours'] for x in prices)
            if hours != list(range(hours[0], 7)):
                raise serializers.ValidationError({'prices': 'Include every duration from the starting hour through 6 hours (e.g. 3, 4, 5, 6).'})
            window_minutes = 1440 if all_day else (minutes(end) - minutes(start)) % 1440
            if any(x['hours'] * 60 > window_minutes for x in prices):
                raise serializers.ValidationError({'prices': 'A duration cannot be longer than the time window.'})
            attrs['prices'] = sorted([{'hours': x['hours'], 'price': str(x['price'])} for x in prices], key=lambda x: x['hours'])
        else:
            if price is None or price <= 0 or price != price.to_integral_value():
                raise serializers.ValidationError({'price': 'A positive whole MMK package price is required.'})
            if prices:
                raise serializers.ValidationError({'prices': 'Duration prices are only for hourly rates.'})
            if kind == 'day' and val('breakfast_included', False):
                raise serializers.ValidationError('Breakfast is configured on night rates only.')
        if kind == 'hourly' and any(Decimal(str(x['price'])) % 1 for x in attrs['prices']):
            raise serializers.ValidationError({'prices': 'MMK prices must be whole amounts.'})
        package = self.context['package']
        others = package.rates.exclude(pk=old.pk if old else None)
        if kind == 'hourly':
            others = others.filter(kind='hourly')
            if others.exists() and (all_day or others.filter(available_24_hours=True).exists()):
                raise serializers.ValidationError('A 24-hour hourly rate cannot coexist with other hourly windows.')
        else:
            others = others.exclude(kind='hourly')
        from types import SimpleNamespace
        proposed = SimpleNamespace(start_time=start, end_time=end)
        if not all_day and any(windows_overlap(proposed, other) for other in others):
            raise serializers.ValidationError('Rate windows overlap.')
        return attrs


class AwareDateTimeField(serializers.DateTimeField):
    def to_internal_value(self, value):
        from django.utils import timezone
        from django.utils.dateparse import parse_datetime
        try:
            parsed = parse_datetime(value) if isinstance(value, str) else value
        except ValueError:
            parsed = None
        if parsed is not None and hasattr(parsed, 'tzinfo') and timezone.is_naive(parsed):
            raise serializers.ValidationError('Include a timezone offset, such as +06:30 or Z.')
        return super().to_internal_value(value)


class HourlyBookingRoomSerializer(serializers.Serializer):
    package_id = serializers.IntegerField(min_value=1)
    room_type_id = serializers.IntegerField(min_value=1)
    hourly_rate_id = serializers.IntegerField(min_value=1, required=False)
    quantity = serializers.IntegerField(min_value=1, max_value=20, default=1)
    physical_room_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, allow_empty=False)


class EstimateSerializer(serializers.Serializer):
    core_business_id = serializers.IntegerField(min_value=1, required=False)
    hotel_id = serializers.IntegerField(min_value=1, required=False)
    package_id = serializers.IntegerField(min_value=1, required=False)
    room_type_id = serializers.IntegerField(min_value=1, required=False)
    rate_type = serializers.ChoiceField(choices=['day', 'night', 'hourly'])
    hourly_rate_id = serializers.IntegerField(min_value=1, required=False)
    start_at = AwareDateTimeField()
    duration_hours = serializers.IntegerField(min_value=1, max_value=6, required=False)
    quantity = serializers.IntegerField(min_value=1, max_value=20, default=1)
    physical_room_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, allow_empty=False)
    rooms = HourlyBookingRoomSerializer(many=True, required=False, allow_empty=False, max_length=20)
    guests = RequestedGuestSerializer(many=True, required=False, default=list)

    def validate(self, attrs):
        business_id = attrs.get('core_business_id')
        if business_id is not None:
            from django.shortcuts import get_object_or_404
            from booking.models import Hotel
            hotel = get_object_or_404(Hotel, core_business_id=business_id, is_active=True)
            if attrs.get('hotel_id') is not None and attrs['hotel_id'] != hotel.pk:
                raise serializers.ValidationError({'core_business_id': 'Hotel identifiers do not match.'})
            attrs['hotel_id'] = hotel.pk
        elif not attrs.get('hotel_id'):
            raise serializers.ValidationError({'core_business_id': 'This field is required.'})
        rooms = attrs.get('rooms')
        if rooms is not None:
            if any(key in self.initial_data for key in ('package_id', 'room_type_id', 'physical_room_ids', 'hourly_rate_id', 'quantity')):
                raise serializers.ValidationError('Use rooms[] or the legacy single-room fields, not both.')
            ids = [room['room_type_id'] for room in rooms]
            if len(ids) != len(set(ids)):
                raise serializers.ValidationError({'rooms': 'Combine duplicate room types using quantity.'})
            if sum(room['quantity'] for room in rooms) > 20:
                raise serializers.ValidationError({'rooms': 'A booking supports at most 20 physical rooms.'})
            if attrs['rate_type'] == 'hourly' and (not attrs.get('duration_hours') or any(not room.get('hourly_rate_id') for room in rooms)):
                raise serializers.ValidationError('Hourly rooms require hourly_rate_id and a shared duration_hours.')
        elif not attrs.get('package_id') or not attrs.get('room_type_id'):
            raise serializers.ValidationError('Provide rooms[] or package_id and room_type_id.')
        return attrs


class StayCreateSerializer(EstimateSerializer):
    contact_name = serializers.CharField(max_length=255)
    contact_phone = serializers.CharField(max_length=64)
    contact_email = serializers.EmailField(required=False, allow_blank=True, default='')
    special_request = serializers.CharField(required=False, allow_blank=True, default='')
    guests = RequestedGuestSerializer(many=True, required=False, default=list)

    def validate_guests(self, guests):
        primary_count = sum(guest.get('is_primary', False) for guest in guests)
        if primary_count > 1:
            raise serializers.ValidationError('Only one primary guest is allowed.')
        if guests and not primary_count:
            guests[0]['is_primary'] = True
        return guests


class ClosureSerializer(serializers.ModelSerializer):
    start_at = AwareDateTimeField(required=False)
    end_at = AwareDateTimeField(required=False, allow_null=True)

    class Meta:
        model = HourlyClosure
        fields = ['id', 'physical_room', 'start_at', 'end_at', 'note', 'is_active']
        extra_kwargs = {'start_at': {'required': False}}

    def validate(self, attrs):
        from django.utils import timezone
        attrs.setdefault('start_at', getattr(self.instance, 'start_at', None) or timezone.now())
        end = attrs.get('end_at', getattr(self.instance, 'end_at', None))
        if end and end <= attrs['start_at']:
            raise serializers.ValidationError('end_at must be after start_at.')
        room = attrs.get('physical_room', getattr(self.instance, 'physical_room', None))
        if room.hotel_id != self.context['hotel'].id:
            raise serializers.ValidationError('Room belongs to another hotel.')
        if not hasattr(room, 'hourly_config') or not room.hourly_config.is_active:
            raise serializers.ValidationError('Room is not enabled for hourly stays.')
        return attrs


class RoomSelectionUpdateSerializer(serializers.Serializer):
    selected_room_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list)
    deselected_room_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list)

    def validate(self, attrs):
        selected, deselected = attrs['selected_room_ids'], attrs['deselected_room_ids']
        if not selected and not deselected:
            raise serializers.ValidationError('Provide selected_room_ids or deselected_room_ids.')
        if len(selected) != len(set(selected)) or len(deselected) != len(set(deselected)):
            raise serializers.ValidationError('Duplicate room IDs are not allowed.')
        if set(selected) & set(deselected):
            raise serializers.ValidationError('A room cannot be selected and deselected in the same request.')
        if 'physical_room_ids' in self.initial_data:
            raise serializers.ValidationError('Use selected_room_ids/deselected_room_ids together, or physical_room_ids for add-only requests.')
        return attrs


class RoomTypeSelectionUpdateSerializer(serializers.Serializer):
    selected_room_type_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list)
    deselected_room_type_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list)

    def validate(self, attrs):
        selected, deselected = attrs['selected_room_type_ids'], attrs['deselected_room_type_ids']
        if not selected and not deselected:
            raise serializers.ValidationError('Provide selected_room_type_ids or deselected_room_type_ids.')
        if len(selected) != len(set(selected)) or len(deselected) != len(set(deselected)):
            raise serializers.ValidationError('Duplicate room type IDs are not allowed.')
        if set(selected) & set(deselected):
            raise serializers.ValidationError('A room type cannot be selected and deselected in the same request.')
        if 'room_type_ids' in self.initial_data:
            raise serializers.ValidationError('Do not mix room_type_ids with selected/deselected room type lists.')
        return attrs


class BusinessIDsField(serializers.ListField):
    child = serializers.IntegerField(min_value=1)

    def to_internal_value(self, data):
        if isinstance(data, str):
            data = data.split(',')
        return super().to_internal_value(data)


class AvailabilitySearchSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=['day', 'night', 'hourly'])
    date = serializers.DateField()
    start_time = serializers.TimeField(required=False)
    duration_hours = serializers.IntegerField(min_value=1, max_value=6, required=False)
    quantity = serializers.IntegerField(min_value=1, max_value=20, default=1)
    hotel_id = serializers.IntegerField(min_value=1, required=False)
    core_business_ids = BusinessIDsField(required=False, allow_empty=False, max_length=200)
    q = serializers.CharField(required=False, allow_blank=True, max_length=200)

    def to_internal_value(self, data):
        if data.get('kind') in ('day', 'night'):
            # Discard before field validation, including blank/invalid leftovers.
            data = {key: value for key, value in data.items()
                    if key not in ('start_time', 'duration_hours')}
        return super().to_internal_value(data)

    def validate(self, attrs):
        if attrs['kind'] == 'hourly':
            if 'start_time' not in attrs or 'duration_hours' not in attrs:
                raise serializers.ValidationError('Hourly search requires start_time and duration_hours.')
            if attrs['start_time'].second or attrs['start_time'].microsecond:
                raise serializers.ValidationError('start_time must use HH:MM minute precision.')
        return attrs


class HotelDiscoverySerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=['day', 'night', 'hourly'], required=False)
    core_business_ids = BusinessIDsField(required=False, allow_empty=False, max_length=200)
    q = serializers.CharField(required=False, allow_blank=True, max_length=200)
