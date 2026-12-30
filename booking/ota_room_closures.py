"""Single close condition per OTA physical room; independent of PMS room status."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from booking.models import (Booking, Hotel, RoomType, PhysicalRoom, PhysicalRoomBlock, RoomAssignment,
                            DailyInventory, OTAPhysicalRoomClosure, BookingRoom)
from booking.hourly_closures import ClosureSelectionSerializer


def require_physical_inventory(hotel):
    if hotel.inventory_mode != Hotel.InventoryMode.PHYSICAL_ROOM:
        raise ValidationError('OTA physical-room inventory requires physical_room mode.')


def closed_room_ids(hotel, check_in, check_out):
    """Night-date overlap; checkout date is excluded, as with OTA allotment closures."""
    if hotel.inventory_mode != Hotel.InventoryMode.PHYSICAL_ROOM:
        return OTAPhysicalRoomClosure.objects.none().values_list('physical_room_id',flat=True)
    tz = ZoneInfo(hotel.timezone)
    start = datetime.combine(check_in, time.min, tzinfo=tz)
    end = datetime.combine(check_out, time.min, tzinfo=tz)
    return OTAPhysicalRoomClosure.objects.filter(physical_room__hotel=hotel, is_active=True,
        start_at__lt=end).filter(Q(end_at__isnull=True) | Q(end_at__gt=start)).values_list('physical_room_id',flat=True)


def condition_data(closure, hotel):
    tz=ZoneInfo(hotel.timezone)
    return {'id':closure.pk,'physical_room':closure.physical_room_id,
        'closure_mode':'close_now' if closure.end_at is None else 'scheduled',
        'start_at':closure.start_at,'end_at':closure.end_at,
        'start_date':closure.start_at.astimezone(tz).date(),
        'end_date':(closure.end_at-timedelta(microseconds=1)).astimezone(tz).date() if closure.end_at else None,
        'note':closure.note}


def closure_statuses(rooms, hotel):
    rooms=list(rooms);now=timezone.now()
    conditions={c.physical_room_id:c for c in OTAPhysicalRoomClosure.objects.filter(
        physical_room_id__in=[r.pk for r in rooms],is_active=True).filter(Q(end_at__isnull=True)|Q(end_at__gt=now))}
    result={}
    for room in rooms:
        c=conditions.get(room.pk)
        # Compatibility for rooms closed by older releases before closure tracking.
        legacy_closed=not room.ota_sale_open
        has_condition=c is not None or legacy_closed
        result[room.pk]={'close_status':('close_now' if c.end_at is None else 'scheduled_close') if c else 'close_now' if legacy_closed else 'available_now',
            'is_closed':legacy_closed or bool(c and c.start_at<=now),
            'has_close_condition':has_condition,'closure_id':c.pk if c else None,
            'close_condition':condition_data(c,hotel) if c else {'id':None,'closure_mode':'close_now',
                'start_at':None,'end_at':None,'start_date':None,'end_date':None,'note':''} if legacy_closed else None}
    return result


def selected_rooms(hotel, data, *, all_key, lock=False):
    qs=PhysicalRoom.objects.filter(hotel=hotel,is_active=True,ota_enabled=True)
    if lock:qs=qs.select_for_update()
    if data.get('room_type_id'):
        if not RoomType.objects.filter(pk=data['room_type_id'],hotel=hotel).exists():
            raise ValidationError({'room_type_id':'Room type does not belong to this hotel.'})
        qs=qs.filter(room_type_id=data['room_type_id'])
    ids=data.get('ids',data.get('physical_room_ids',[]))
    if not data.get(all_key):qs=qs.filter(pk__in=ids)
    rooms=list(qs.order_by('pk'))
    if not rooms or (not data.get(all_key) and len(rooms)!=len(ids)):
        raise ValidationError({'physical_room_ids':'Select active OTA rooms belonging to this hotel and room type.'})
    return rooms


def _refresh(rooms):
    from booking.services import ensure_daily_inventory_for_room_type
    for rt_id in sorted({r.room_type_id for r in rooms}):
        ensure_daily_inventory_for_room_type(RoomType.objects.get(pk=rt_id))


@transaction.atomic
def close_selection(hotel, raw):
    require_physical_inventory(hotel)
    Hotel.objects.select_for_update().get(pk=hotel.pk)
    serializer=ClosureSelectionSerializer(data=raw);serializer.is_valid(raise_exception=True)
    data=serializer.validated_data
    rooms=selected_rooms(hotel,data,all_key='close_all',lock=True)
    now=timezone.now();ids=[r.pk for r in rooms];tz=ZoneInfo(hotel.timezone)
    OTAPhysicalRoomClosure.objects.filter(physical_room_id__in=ids,is_active=True,end_at__lte=now).update(is_active=False)
    statuses=closure_statuses(rooms,hotel)
    if any(s['has_close_condition'] for s in statuses.values()):
        raise ValidationError({'physical_room_ids':'A room can have only one close condition. Reopen it first.'})
    if data['closure_mode']=='close_now':
        start,end=now,None
    else:
        start=datetime.combine(data['start_date'],time.min,tzinfo=tz)
        end=datetime.combine(data['end_date']+timedelta(days=1),time.min,tzinfo=tz)
        if end<=now:
            raise ValidationError({'end_date':'The scheduled closure has already ended.'})
    start_day=start.astimezone(tz).date()
    end_day=end.astimezone(tz).date() if end else None
    conflicts=RoomAssignment.objects.filter(physical_room_id__in=ids,released_at__isnull=True,
        booking_room__booking__source=Booking.Source.OTA,
        booking_room__booking__status__in=['pending_payment','waiting_payment','confirmed','checked_in'])
    conflicts=conflicts.filter(Q(booking_room__booking__check_out__gt=start_day)|Q(booking_room__booking__status='checked_in',booking_room__booking__check_out__lte=now.astimezone(tz).date()))
    if end_day:conflicts=conflicts.filter(booking_room__booking__check_in__lt=end_day)
    conflicts=conflicts.exclude(booking_room__booking__status__in=Booking.PAYMENT_PENDING_STATUSES,
        booking_room__booking__hold_expires_at__lte=now)
    bids=list(conflicts.values_list('booking_room__booking_id',flat=True).distinct())
    if bids:
        raise ValidationError({'conflicting_booking_ids':[str(bid) for bid in bids]})
    closures=[OTAPhysicalRoomClosure.objects.create(physical_room=r,start_at=start,end_at=end,note=data['note']) for r in rooms]
    if end is None:PhysicalRoom.objects.filter(pk__in=ids).update(ota_sale_open=False)
    # Retain the existing protection for held/unassigned inventory, not just assignments.
    for rt_id in sorted({r.room_type_id for r in rooms}):
        rt=RoomType.objects.select_related('hotel').get(pk=rt_id)
        rows=DailyInventory.objects.select_for_update().filter(room_type_id=rt_id,stay_date__gte=max(start_day,now.astimezone(tz).date()))
        if end_day:rows=rows.filter(stay_date__lt=end_day)
        from booking.services import ota_sellable_room_count_for_date
        for inventory in rows:
            capacity=ota_sellable_room_count_for_date(rt,inventory.stay_date)
            # Assigned stays are already subtracted by the capacity helper.
            assigned=RoomAssignment.objects.filter(physical_room__room_type_id=rt_id,released_at__isnull=True,
                booking_room__booking__status__in=['pending_payment','waiting_payment','confirmed','checked_in'],
                booking_room__booking__check_in__lte=inventory.stay_date,
                booking_room__booking__check_out__gt=inventory.stay_date).values('physical_room_id').distinct().count()
            if max(inventory.held_rooms+inventory.reserved_rooms-assigned,0)>capacity:
                raise ValidationError({'inventory':'Closing these rooms would leave insufficient capacity for existing commitments.'})
    _refresh(rooms)
    return [condition_data(c,hotel) for c in closures]


@transaction.atomic
def reopen_selection(hotel, raw):
    require_physical_inventory(hotel)
    Hotel.objects.select_for_update().get(pk=hotel.pk)
    class Input(serializers.Serializer):
        physical_room_ids=serializers.ListField(child=serializers.IntegerField(min_value=1),required=False,allow_empty=False)
        room_type_id=serializers.IntegerField(min_value=1,required=False)
        reopen_all=serializers.BooleanField(default=False)
        def validate(self,data):
            ids=data.get('physical_room_ids',[])
            if data['reopen_all']:
                if not data.get('room_type_id') or ids:raise ValidationError('reopen_all requires room_type_id and no room IDs.')
            elif not ids or len(ids)!=len(set(ids)):raise ValidationError('Select unique physical room IDs.')
            return data
    serializer=Input(data=raw);serializer.is_valid(raise_exception=True)
    rooms=selected_rooms(hotel,serializer.validated_data,all_key='reopen_all',lock=True)
    statuses=closure_statuses(rooms,hotel)
    ids=[r.pk for r in rooms if statuses[r.pk]['has_close_condition']]
    OTAPhysicalRoomClosure.objects.filter(physical_room_id__in=ids,is_active=True).update(is_active=False)
    PhysicalRoom.objects.filter(pk__in=ids).update(ota_sale_open=True)
    _refresh(rooms)
    return {'reopened_room_ids':ids,'reopened_room_count':len(ids)}


def assert_closure_capacity(room_type, check_in, check_out, quantity, source):
    """Revalidate dated physical OTA closures before issuing a quote/hold."""
    hotel=room_type.hotel
    if source != Booking.Source.OTA or hotel.inventory_mode != Hotel.InventoryMode.PHYSICAL_ROOM:
        return
    if not closed_room_ids(hotel,check_in,check_out).filter(physical_room__room_type=room_type).exists():
        return
    from booking.services import ota_sellable_room_count_for_date
    day=check_in
    while day<check_out:
        unassigned=0
        commitments=BookingRoom.objects.filter(room_type=room_type,
            booking__inventory_mode='physical_room',booking__hotel_ota_inventory_released=False,
            booking__status__in=['pending_payment','waiting_payment','confirmed','checked_in'],
            booking__check_in__lte=day,booking__check_out__gt=day).exclude(
                booking__status__in=Booking.PAYMENT_PENDING_STATUSES,booking__hold_expires_at__lte=timezone.now()
            ).prefetch_related('assignments')
        for booked in commitments:
            assigned=sum(a.released_at is None for a in booked.assignments.all())
            unassigned+=max(booked.quantity-assigned,0)
        if quantity+unassigned>ota_sellable_room_count_for_date(room_type,day):
            raise ValidationError({'rooms':'Insufficient OTA physical rooms for the requested dates because online sales are closed.'})
        day+=timedelta(days=1)
