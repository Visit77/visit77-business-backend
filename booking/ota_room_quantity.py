from collections import defaultdict
from zoneinfo import ZoneInfo
from django.utils import timezone
from booking.models import Booking, RoomType, PhysicalRoom, RoomAssignment
from booking.floor_ordering import floor_sort_key
from booking.ota_room_closures import closure_statuses


def room_quantity(hotel, *, room_type_id=None):
    types=RoomType.objects.filter(hotel=hotel,core_active=True).order_by('name','id')
    if room_type_id is not None:types=types.filter(pk=room_type_id)
    types=list(types)
    rooms=list(PhysicalRoom.objects.filter(hotel=hotel,room_type_id__in=[r.pk for r in types],is_active=True,ota_enabled=True))
    rooms.sort(key=lambda r:(r.building.casefold(),floor_sort_key(r.floor),r.room_number.casefold(),r.pk))
    statuses=closure_statuses(rooms,hotel)
    bookings=defaultdict(set)
    for room_id,bid in RoomAssignment.objects.filter(physical_room_id__in=[r.pk for r in rooms],
        booking_room__booking__hotel=hotel,booking_room__booking__source=Booking.Source.OTA,
        booking_room__booking__status__in=['confirmed','checked_in','checked_out']).values_list('physical_room_id','booking_room__booking_id'):
        bookings[room_id].add(bid)
    rows_by_type=defaultdict(list);bookings_by_type=defaultdict(set);all_bookings=set()
    for room in rooms:
        bookings_by_type[room.room_type_id].update(bookings[room.pk]);all_bookings.update(bookings[room.pk])
        rows_by_type[room.room_type_id].append({'id':room.pk,'core_physical_room_id':room.core_physical_room_id,
            'room_number':room.room_number,'room_type_id':room.room_type_id,'floor':room.floor,'building':room.building,
            'status':room.status,'ota_enabled':True,'is_selected':True,'booking_count':len(bookings[room.pk]),**statuses[room.pk]})
    cards=[]
    for rt in types:
        selected=rows_by_type[rt.pk]
        cards.append({'id':rt.pk,'core_room_type_id':rt.core_room_type_id,'name':rt.name,'cover_image_url':rt.cover_image_url,
            'core_active':rt.core_active,'ota_room_count':len(selected),
            'closed_room_count':sum(row['has_close_condition'] for row in selected),
            'booking_count':len(bookings_by_type[rt.pk]),'rooms':selected})
    return {'hotel_id':hotel.pk,'inventory_mode':hotel.inventory_mode,'timezone':hotel.timezone,
        'as_of':timezone.localtime(timezone.now(),ZoneInfo(hotel.timezone)),
        'total_ota_room_count':len(rooms),'total_closed_room_count':sum(s['has_close_condition'] for s in statuses.values()),
        'total_booking_count':len(all_bookings),'room_types':cards}
