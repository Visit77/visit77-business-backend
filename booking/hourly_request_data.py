"""Normalize OTA-style multipart room/guest fields for hourly booking inputs."""
import json
import re
from collections.abc import Mapping

from rest_framework.exceptions import ValidationError


ROW_FIELD = re.compile(
    r"^(rooms?|guests?)\[(\d+)\]\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
)
ROOM_PREFERENCE = re.compile(
    r"^rooms?\[(\d+)\]\[(?:['\"])?preferences(?:['\"])?\]"
    r"\[(?:['\"])?([a-zA-Z_][a-zA-Z0-9_]*)(?:['\"])?\]$"
)


def json_field(value, key):
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        raise ValidationError({key: 'Must be valid JSON when using form-data.'})


def hourly_request_data(request):
    raw = request.data
    if not isinstance(raw, Mapping):
        raise ValidationError('Expected an object.')
    if not hasattr(raw, 'getlist'):
        return dict(raw)  # Preserve the existing JSON request shape.
    if getattr(request, 'FILES', None):
        raise ValidationError('Hourly estimate/booking accepts text form fields. Upload guest documents separately.')
    data = raw.dict()
    rows = {'rooms': {}, 'guests': {}}
    for key, value in raw.items():
        match = ROOM_PREFERENCE.fullmatch(key)
        if match:
            index, field = int(match[1]), match[2]
            preferences = rows['rooms'].setdefault(index, {}).setdefault('preferences', {})
            if not isinstance(preferences, dict) or field in preferences or len(raw.getlist(key)) != 1:
                raise ValidationError({key: 'Duplicate or conflicting room preference.'})
            preferences[field] = value
            data.pop(key, None)
            continue
        match = ROW_FIELD.fullmatch(key)
        if not match:
            if key.startswith(('room[', 'rooms[', 'guest[', 'guests[')):
                raise ValidationError({key: 'Invalid indexed room/guest field.'})
            continue
        root, index, field = match[1], int(match[2]), match[3]
        collection = 'rooms' if root in {'room', 'rooms'} else 'guests'
        row = rows[collection].setdefault(index, {})
        if field in row or len(raw.getlist(key)) != 1:
            raise ValidationError({key: 'Duplicate or conflicting field.'})
        if collection == 'rooms' and field in {'preferences', 'physical_room_ids', 'meal_plan_ids'}:
            value = json_field(value, key)
        row[field] = value
        data.pop(key, None)
    for field, indexed in rows.items():
        if indexed:
            if field in raw:
                raise ValidationError({field: 'Use a JSON array or indexed fields, not both.'})
            indexes = sorted(indexed)
            if indexes != list(range(len(indexes))):
                raise ValidationError({field: 'Indexes must start at 0 and be consecutive.'})
            data[field] = [indexed[index] for index in indexes]
        elif field in data:
            data[field] = json_field(data[field], field)
    if 'physical_room_ids' in data:
        data['physical_room_ids'] = json_field(data['physical_room_ids'], 'physical_room_ids')
    return data
