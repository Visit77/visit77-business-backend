"""Date-free hourly room catalog, independent of vacancy."""
from django.db.models import Count
from booking.models import PhysicalRoom
from booking.hourly_public import configured_links
from booking.hourly_serializers import RateSerializer
from booking.room_beds import snapshot_bed_type
from booking.room_views import snapshot_room_views


def room_types(hotel):
    links = list(configured_links().filter(package__hotel=hotel))
    counts = dict(PhysicalRoom.objects.filter(hotel=hotel, is_active=True,
        hourly_config__is_active=True).values('room_type_id').annotate(total=Count('id')).values_list('room_type_id', 'total'))
    rows = []
    for link in links:
        rt, package = link.room_type, link.package
        snapshot = rt.core_snapshot or {}
        rates = {kind: [RateSerializer(rate).data for rate in package.rates.all() if rate.kind == kind]
                 for kind in ('day', 'night', 'hourly')}
        rows.append({
            'id': rt.pk, 'core_room_type_id': rt.core_room_type_id,
            'hotel_id': hotel.pk, 'core_business_id': hotel.core_business_id,
            'name': rt.name, 'description': rt.description, 'cover_image_url': rt.cover_image_url,
            'photos': snapshot.get('photos') or [], 'bed_type': snapshot_bed_type(snapshot),
            'beds': snapshot.get('beds') or [], 'room_views': snapshot_room_views(snapshot),
            'amenities': snapshot.get('amenities') or [], 'facilities': snapshot.get('facilities') or [],
            'size_sqft': snapshot.get('size_sqft'), 'room_area': snapshot.get('room_area'),
            'area_unit': snapshot.get('area_unit'), 'max_adults': rt.max_adults,
            'max_children': rt.max_children, 'max_occupancy': rt.max_occupancy,
            'package_id': package.pk, 'package_name': package.name,
            'hourly_enabled': True, 'hourly_room_count': counts.get(rt.pk, 0),
            'refundable': False, 'cancellation_policy': {'type': 'non_refundable', 'label': 'Non-refundable'},
            'rates': {'day': next(iter(rates['day']), None),
                      'night': next(iter(rates['night']), None), 'hourly': rates['hourly']},
        })
    return rows
