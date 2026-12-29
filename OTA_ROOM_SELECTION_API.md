# OTA physical room selection by room type

```http
GET /api/v1/admin/ota-rooms/selection/?room_type_id=2292
X-Booking-Admin-Key: {{booking_admin_key}}
X-Booking-Business-ID: {{core_business_id}}
```

`room_type_id` is the Booking Engine room-type ID, as on hourly room selection.
The selected hotel must use `physical_room` inventory and have OTA/OTA+PMS access
or an active qualifying trial. Count mode is not silently switched.

With `room_type_id`, `data` is a flat physical-room list:

```json
{
  "id": 81,
  "core_physical_room_id": 1001,
  "room_type_id": 2292,
  "room_type_name": "Deluxe",
  "room_number": "101",
  "building_id": 1,
  "building": "Main",
  "floor_id": 2,
  "floor": "1",
  "status": "occupied",
  "is_selected": false,
  "ota_enabled": false,
  "ota_sale_open": true,
  "can_add_to_ota": true
}
```

All active rooms in that type are listed regardless of current operational
status or PMS reservation. Enrolling a room changes OTA pool membership, not its
status/booking/assignment. Actual sellability still uses existing status,
pricing and availability rules. Inactive rooms are excluded.

Filter the list with `&is_selected=false` or `&is_selected=true`.
Invalid booleans/IDs return 400; a type outside the business returns 404.

```http
PUT /api/v1/admin/ota-rooms/selection/?room_type_id=2292
Content-Type: application/json
```

```json
{
  "selected_room_ids": [81, 82],
  "deselected_room_ids": [83]
}
```

All IDs must belong to that hotel and type; updates are atomic. Occupied or
reserved rooms can be added. Existing booking commitments still prevent unsafe
capacity reductions when removing rooms. New selections open their OTA sale flag;
re-selecting an already selected closed room preserves its sale closure.
Returns the same type-scoped flat list and optional `is_selected` filtering.

Without `room_type_id`, the existing grouped GET/PUT and room-type-count inventory
behavior is retained. No schema migration is needed for this OTA selection change.

Import `postman/Visit77-OTA-Room-Selection.postman_collection.json` for five
requests with actual isolated response examples. Set the base URL, admin key,
business ID, local room-type ID and physical-room ID.
