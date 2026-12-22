"""Date-free hotel discovery; this is a configured-service catalog, not availability."""
from decimal import Decimal, InvalidOperation
from booking.hourly_public import configured_links, public_hourly_enabled

KINDS = ['day', 'night', 'hourly']


def offered_prices(rate):
    if rate.kind not in KINDS:
        return []
    start, end = rate.start_time, rate.end_time
    if not (rate.kind == 'hourly' and rate.available_24_hours):
        if start is None or end is None or start == end:
            return []
        if rate.kind == 'day' and end <= start:
            return []
    window_minutes = 1440 if rate.available_24_hours else ((end.hour*60+end.minute)-(start.hour*60+start.minute)) % 1440
    base = {'kind': rate.kind, 'currency': rate.currency, 'start_time': start.isoformat() if start else None,
        'end_time': end.isoformat() if end else None, 'available_24_hours': rate.available_24_hours}
    if rate.kind != 'hourly':
        if rate.price is None or rate.price <= 0:
            return []
        return [dict(base, price=rate.price, duration_hours=window_minutes/60)]
    offers = []
    for item in rate.prices:
        try:
            hours, price = item['hours'], Decimal(str(item['price']))
            if hours not in range(1, 7) or not price.is_finite() or price <= 0 or hours*60 > window_minutes:
                continue
        except (KeyError, TypeError, InvalidOperation, ValueError):
            continue
        offers.append(dict(base, price=price, duration_hours=hours))
    return offers


def discover(data):
    links = configured_links()
    if data.get('core_business_ids'):
        links = links.filter(package__hotel__core_business_id__in=data['core_business_ids'])
    if data.get('q'):
        from django.db.models import Q
        links = links.filter(Q(package__hotel__name__icontains=data['q']) | Q(package__hotel__address__icontains=data['q']))
    results, type_ids, minima = {}, {}, {}
    for link in links:
        hotel = link.package.hotel
        if not public_hourly_enabled(hotel):
            continue
        offers = [offer for rate in link.package.rates.all() for offer in offered_prices(rate)]
        if not offers:
            continue
        if hotel.pk not in results:
            results[hotel.pk] = {'id': hotel.pk, 'core_business_id': hotel.core_business_id,
                'name': hotel.name, 'cover_image_url': hotel.cover_image_url, 'address': hotel.address,
                'timezone': hotel.timezone, 'package': hotel.package, 'available_kinds': [],
                'room_type_count': 0, 'from_prices': [], 'refundable': False}
            type_ids[hotel.pk], minima[hotel.pk] = set(), {}
        type_ids[hotel.pk].add(link.room_type_id)
        for offer in offers:
            key = (offer['kind'], offer['currency'])
            previous = minima[hotel.pk].get(key)
            rank = lambda item: (item['duration_hours'], item['price']) if item['kind'] == 'hourly' else (item['price'], item['duration_hours'])
            if previous is None or rank(offer) < rank(previous):
                minima[hotel.pk][key] = offer
    hotels = []
    for hid, hotel in results.items():
        offers = minima[hid]
        hotel['available_kinds'] = [kind for kind in KINDS if any(key[0] == kind for key in offers)]
        if data.get('kind') and data['kind'] not in hotel['available_kinds']:
            continue
        hotel['room_type_count'] = len(type_ids[hid])
        hotel['from_prices'] = [offers[key] for key in sorted(offers, key=lambda k: (KINDS.index(k[0]), k[1]))]
        hotels.append(hotel)
    return hotels


def directory_hotels(request, hotels):
    """Render live Core directory cards, retaining its envelope and seeded pages."""
    import httpx
    from django.conf import settings
    from rest_framework.exceptions import ValidationError
    from booking.integrations.core import CoreIntegrationError
    from rest_framework.response import Response

    params = request.query_params.dict()
    for key in ('limit', 'offset'):
        if key in params:
            try:
                if int(params[key]) < 1:
                    raise ValueError
            except (ValueError, TypeError):
                raise ValidationError({key: 'Use a positive integer.'})
    if 'limit' in params or 'offset' in params:
        params.setdefault('limit', '20')
        params.setdefault('offset', '1')
        if int(params['limit']) > 100:
            raise ValidationError({'limit': 'Maximum limit is 100.'})
    body = {key: value for key, value in params.items()
            if key not in ('seed', 'limit', 'offset', 'kind', 'core_business_ids')}
    body['business_ids'] = [hotel['core_business_id'] for hotel in hotels]
    # Preserve the public caller, never the configured service-account identity.
    headers = {name: request.headers[name] for name in
               ('Authorization', 'Accept-Language', 'CF-IPCountry', 'CF-Connecting-IP', 'X-Real-IP', 'X-Forwarded-For')
               if request.headers.get(name)}
    headers.setdefault('X-Forwarded-For', request.META.get('REMOTE_ADDR', ''))
    try:
        response = httpx.post(f"{settings.CORE_BASE_URL.rstrip('/')}/blog/directory/",
                              params=params, json=body, headers=headers, timeout=20)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise CoreIntegrationError('Unable to load Core directory hotel cards.') from exc
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), list):
        raise CoreIntegrationError('Core returned an invalid directory response.')
    metadata = {hotel['core_business_id']: hotel for hotel in hotels}
    for card in payload['data'] + payload.get('top_list', []):
        hotel = metadata.get(card.get('biz_id'))
        if hotel:
            card.update({key: hotel[key] for key in
                         ('core_business_id', 'available_kinds', 'room_type_count', 'from_prices', 'refundable')})
            card['booking_hotel_id'] = hotel['id']
    payload['core_business_ids'] = list(metadata)
    payload['availability_calculated'] = False
    return Response(payload)
