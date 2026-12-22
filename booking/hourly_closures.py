"""Atomic single/multiple physical-room closure selection for hourly sales."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from booking.models import PhysicalRoom, RoomType, HourlyClosure
from booking.hourly_serializers import ClosureSerializer
from booking.hourly_services import live_stays


class ClosureSelectionSerializer(serializers.Serializer):
    physical_room = serializers.IntegerField(min_value=1, required=False)
    physical_room_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, allow_empty=False)
    room_type_id = serializers.IntegerField(min_value=1, required=False)
    close_all = serializers.BooleanField(default=False)
    closure_mode = serializers.ChoiceField(choices=['close_now', 'scheduled'])
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)
    note = serializers.CharField(required=False, allow_blank=True, default='')

    def validate(self, data):
        if data.get('physical_room') and 'physical_room_ids' in data:
            raise serializers.ValidationError('Use physical_room or physical_room_ids.')
        ids = data.get('physical_room_ids', [data['physical_room']] if 'physical_room' in data else [])
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError({'physical_room_ids': 'Duplicate IDs are not allowed.'})
        if data['close_all']:
            if not data.get('room_type_id') or ids:
                raise serializers.ValidationError('close_all requires room_type_id and no physical room IDs.')
        elif not ids:
            raise serializers.ValidationError({'physical_room_ids': 'Select at least one room.'})
        if data['closure_mode'] == 'scheduled':
            if not data.get('start_date') or not data.get('end_date'):
                raise serializers.ValidationError('Scheduled closure requires start_date and end_date.')
            if data['end_date'] < data['start_date']:
                raise serializers.ValidationError({'end_date': 'Must be on or after start_date.'})
        data['ids'] = ids
        return data


@transaction.atomic
def close_selection(hotel, raw):
    serializer = ClosureSelectionSerializer(data=raw)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    if data.get('room_type_id'):
        if not RoomType.objects.filter(pk=data['room_type_id'], hotel=hotel).exists():
            raise serializers.ValidationError({'room_type_id': 'Room type does not belong to this hotel.'})
    rooms = PhysicalRoom.objects.select_for_update().filter(hotel=hotel, is_active=True, hourly_config__is_active=True)
    if data.get('room_type_id'):
        rooms = rooms.filter(room_type_id=data['room_type_id'])
    if not data['close_all']:
        rooms = rooms.filter(pk__in=data['ids'])
    rooms = list(rooms.order_by('pk'))
    if not rooms or (not data['close_all'] and len(rooms) != len(data['ids'])):
        raise serializers.ValidationError({'physical_room_ids': 'Select active hourly rooms belonging to this hotel and room type.'})
    ids = [room.pk for room in rooms]
    if data['closure_mode'] == 'close_now':
        start, end = timezone.now(), None
    else:
        tz = ZoneInfo(hotel.timezone)
        start = timezone.make_aware(datetime.combine(data['start_date'], time.min), tz)
        end = timezone.make_aware(datetime.combine(data['end_date'] + timedelta(days=1), time.min), tz)
    conflicts = live_stays().filter(reservations__physical_room_id__in=ids).filter(
        Q(blocked_until__gt=start) | Q(booking__status='checked_in', blocked_until__lte=timezone.now()))
    if end:
        conflicts = conflicts.filter(start_at__lt=end)
    booking_ids = list(conflicts.values_list('booking_id', flat=True).distinct())
    if booking_ids:
        raise serializers.ValidationError({'conflicting_booking_ids': [str(bid) for bid in booking_ids]})
    existing = HourlyClosure.objects.filter(physical_room_id__in=ids, is_active=True).filter(
        Q(end_at__isnull=True) | Q(end_at__gt=timezone.now()))
    if existing.exists():
        raise serializers.ValidationError({'physical_room_ids': 'A room can have only one close condition. Reopen it first.'})
    closures = [HourlyClosure.objects.create(physical_room=room, start_at=start, end_at=end, note=data['note']) for room in rooms]
    return ClosureSerializer(closures, many=True).data


def closure_statuses(rooms, hotel):
    now = timezone.now()
    ids = [room.pk for room in rooms]
    conditions = {}
    for closure in HourlyClosure.objects.filter(physical_room_id__in=ids, is_active=True).filter(
            Q(end_at__isnull=True) | Q(end_at__gt=now)).order_by('-id'):
        conditions.setdefault(closure.physical_room_id, closure)
    result = {}
    tz = ZoneInfo(hotel.timezone)
    for room in rooms:
        closure = conditions.get(room.pk)
        result[room.pk] = {
            'close_status': ('close_now' if closure.end_at is None else 'scheduled_close') if closure else 'available_now',
            'has_close_condition': closure is not None,
            'closure_id': closure.pk if closure else None,
            'close_condition': {'id': closure.pk, 'closure_mode': 'close_now' if closure.end_at is None else 'scheduled',
                'start_at': closure.start_at, 'end_at': closure.end_at,
                'start_date': timezone.localtime(closure.start_at, tz).date(),
                'end_date': timezone.localtime(closure.end_at - timedelta(microseconds=1), tz).date() if closure.end_at else None,
                'note': closure.note} if closure else None,
        }
    return result


@transaction.atomic
def reopen_selection(hotel, raw):
    class Input(serializers.Serializer):
        physical_room_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, allow_empty=False)
        room_type_id = serializers.IntegerField(min_value=1, required=False)
        reopen_all = serializers.BooleanField(default=False)
    serializer = Input(data=raw)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    ids = data.get('physical_room_ids', [])
    if data['reopen_all']:
        if not data.get('room_type_id') or ids:
            raise serializers.ValidationError('reopen_all requires room_type_id and no room IDs.')
    elif not ids or len(ids) != len(set(ids)):
        raise serializers.ValidationError('Select unique physical room IDs.')
    if data.get('room_type_id') and not RoomType.objects.filter(pk=data['room_type_id'], hotel=hotel).exists():
        raise serializers.ValidationError('Room type does not belong to this hotel.')
    rooms = PhysicalRoom.objects.select_for_update().filter(hotel=hotel, is_active=True, hourly_config__is_active=True)
    if data.get('room_type_id'):
        rooms = rooms.filter(room_type_id=data['room_type_id'])
    if not data['reopen_all']:
        rooms = rooms.filter(pk__in=ids)
    rooms = list(rooms.order_by('pk'))
    if not data['reopen_all'] and len(rooms) != len(ids):
        raise serializers.ValidationError('Select enabled hourly rooms belonging to this hotel.')
    closed = HourlyClosure.objects.filter(physical_room_id__in=[r.pk for r in rooms], is_active=True).filter(
        Q(end_at__isnull=True) | Q(end_at__gt=timezone.now()))
    reopened_ids = list(closed.values_list('physical_room_id', flat=True).distinct())
    closed.update(is_active=False)
    return {'reopened_room_ids': reopened_ids, 'reopened_room_count': len(reopened_ids)}
