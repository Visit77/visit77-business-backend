"""Guest-facing timing for timestamp-based hourly/day/night bookings."""
from decimal import Decimal
from zoneinfo import ZoneInfo


def time_label(value):
    return value.strftime('%I:%M %p').lstrip('0').replace(':00 ', ' ')


def hourly_confirmation_details(booking):
    if booking.source != 'hourly':
        return None
    stay = booking.hourly_stay
    start = stay.start_at.astimezone(ZoneInfo(booking.hotel.timezone))
    end = stay.end_at.astimezone(ZoneInfo(booking.hotel.timezone))
    kind = stay.rate_snapshot.get('rate_type') or stay.rate.kind
    if kind == 'hourly':
        hours = Decimal(str((stay.end_at - stay.start_at).total_seconds())) / Decimal(3600)
        label = f"Hourly ({format(hours.normalize(), 'f')} hrs)"
    else:
        name = {'day': 'Day Stay', 'night': 'Night Stay'}[kind]
        label = f'{name} ({time_label(start)} - {time_label(end)})'
    rows = stay.rate_snapshot.get('rooms') or [dict(stay.rate_snapshot,
        room_type_name=stay.room_type.name, quantity=stay.quantity)]
    time_range = f'{time_label(start)} – {time_label(end)}'
    stay_type_label = f"Hourly ({format(hours.normalize(), 'f')}hrs)" if kind == 'hourly' else name
    return {'check_in': f'{start:%d %b %Y}',
        'stay_time_range': time_range, 'stay_type_label': stay_type_label,
        'stay_text': f'{time_range} / {stay_type_label}',
        'check_in_date': start.strftime('%d %b %Y, %A'), 'check_in_time': '',
        'stay_label': label, 'room_details': ' • '.join(
            f"{row.get('room_type_name') or stay.room_type.name} x {row.get('quantity', 1)}" for row in rows),
        'room_summary': '\n'.join(f"Room: {row.get('room_type_name') or stay.room_type.name} x {row.get('quantity', 1)}" for row in rows)}
