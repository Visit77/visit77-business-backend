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
capacity reductions when removing rooms. New selections open their OTA sale flag unless a tracked physical-room close
condition is still active; existing tracked conditions and already selected
rooms retain their closure until explicitly reopened.
Returns the same type-scoped flat list and optional `is_selected` filtering.

Without `room_type_id`, the existing grouped GET/PUT and room-type-count inventory
behavior is retained. No schema migration is needed for this OTA selection change.

Import `postman/Visit77-OTA-Room-Selection.postman_collection.json` for five
requests with actual isolated response examples. Set the base URL, admin key,
business ID, local room-type ID and physical-room ID.

## OTA+PMS physical inventory: hourly-style Room Quantity

These endpoints apply **only to `physical_room` inventory**. The existing
`room_type_count` selection/inventory APIs and `/admin/ota-inventory-closures/`
room-count closure behavior remain unchanged. The new endpoints reject count mode.

### 1. Load all room-type cards

```http
GET /api/v1/admin/ota-rooms/room-quantity/
```

Optional `room_type_id` scopes the cards. Every hotel room type is included,
including types with no physical rooms or no OTA-selected physical rooms.
There is no hourly package/room-type enrollment step.

`data` contains `hotel_id`, `inventory_mode`, `timezone`, `as_of`,
`total_ota_room_count`, `total_closed_room_count`, `total_booking_count`,
`room_types[]`. Each card contains:

```json
{
  "id": 2292,
  "core_room_type_id": 3001,
  "name": "Deluxe",
  "cover_image_url": "",
  "core_active": true,
  "ota_room_count": 0,
  "closed_room_count": 0,
  "booking_count": 0,
  "rooms": []
}
```

Only active OTA-enabled rooms are nested under each card. Rooms contain their
ID, Core physical-room ID, room number/type, floor, building, physical `status`,
`ota_enabled`, `is_selected`, `booking_count`, and these close fields:

* `close_status`: `available_now`, `close_now`, or `scheduled_close`.
* `is_closed`: whether sales are closed now (a future schedule returns false).
* `has_close_condition`: includes both current and future conditions.
* `closure_id` and `close_condition`: mode, start/end timestamps, inclusive
  hotel-local start/end dates, note. No condition returns null.

`available_now` describes the online-sale condition, not physical vacancy.
Closed counts include scheduled future conditions, matching the hourly cards.
Booking counts include confirmed/checked-in/checked-out OTA bookings assigned to
selected rooms; bookings are deduplicated per type and hotel. Pending/cancelled/
expired bookings and PMS-origin bookings are excluded from those display counts.

### 2. Add rooms

Continue using the existing GET/PUT selection endpoint described above. All room
operational states can be enrolled; OTA enrollment does not change PMS stays.

### 3. Close Online Sale selector and room status

```http
GET /api/v1/admin/ota-rooms/rooms/?room_type_id=2292&close=true
GET /api/v1/admin/ota-rooms/rooms/81/
```

The list contains OTA-enabled rooms. `close=true` returns rooms without a close
condition. `reopen=true` returns rooms with either Close Now or Scheduled Close.
Both flags together return 400. The type-scoped `selection/` response also
includes the same close-condition fields and supports these flags.

### 4. Close Now / Schedule Close

```http
POST /api/v1/admin/ota-rooms/closures/
```

```json
{
  "physical_room_ids": [81, 82],
  "closure_mode": "scheduled",
  "start_date": "2027-01-05",
  "end_date": "2027-01-08",
  "note": "Scheduled online-sale closure"
}
```

For immediate indefinite closure send `closure_mode: "close_now"` without dates.
For all selected rooms of a type, send `close_all: true`, `room_type_id: 2292`
and omit `physical_room_ids`. Explicit IDs must be unique and match the business,
optional type and selected OTA pool. Dates are hotel-local and inclusive as
night dates; OTA checkout date is excluded from stay-night overlap.

Each room has at most one current/future close condition. Reopen before replacing
it, even when the replacement's dates would not overlap. Past expired schedules
stop affecting availability and are retired when a new condition is saved.
The entire batch is atomic. Existing overlapping active/upcoming OTA assignments and unsafe
held/unassigned inventory commitments reject closing; existing reservations are
never cancelled or released by this action. PMS room status/stays are unchanged.

Scheduled conditions affect dated OTA availability, quote/create validation and
physical assignment. They do not block ordinary PMS operations or hourly sales.
No Beat job is needed to activate/expire schedules; availability checks dates.

```http
GET /api/v1/admin/ota-rooms/closures/?room_type_id=2292
```

Lists tracked current/future physical-room conditions. Existing closed-sale flags
from older releases are recognized by the new status projection as well.

### 5. Reopen / cancel a future schedule

```http
POST /api/v1/admin/ota-rooms/reopen/
```

```json
{"physical_room_ids": [81, 82]}
```

Or `{"reopen_all": true, "room_type_id": 2292}`. This cancels the selected
condition (including future schedules), reopens the legacy sale flag and returns
`reopened_room_ids`, `reopened_room_count`. Reopening an already open selected
room is harmless. A reopened schedule will not activate later.

The old per-room `sale-status/` API interoperates with these physical conditions:
open cancels a schedule, close creates an immediate condition after its existing
booking/capacity checks. Count-mode behavior of that API is unchanged.

## Deploy and examples

Run Booking migrations including `0104_otaphysicalroomclosure`, then restart the
Booking API and worker release. The migration tracks existing closed selected
physical OTA rooms without changing their sale flags; count-mode rooms/closures
are not migrated or rewritten. Existing price and capacity configuration is retained.

The Postman collection now includes the folder **OTA physical inventory - Room
Quantity and single close condition**, with 14 requests/actual isolated response
examples for the full flow. Set future `closure_start_date`, `closure_end_date`
and the existing business/type/physical-room variables before using the schedule
examples.

### Room-selection alias

`/api/v1/admin/ota-rooms/room-selection/` is an alias of
`/api/v1/admin/ota-rooms/selection/`. Both use the same view, methods, headers,
query filters, request bodies and responses; no redirect is performed.

Room quantity includes only `core_active: true` room types. Active types with
zero OTA rooms remain visible; archived types and their rooms are excluded from
quantity cards and summary totals. This does not modify `room_type_count` inventory.

Selection responses (including the room-selection alias) omit room view, room
standard and bed details: `room_view`, `room_views`, `room_standard`,
`room_standard_id`, `beds`, `bed_type`, `bed_types`. Other room-detail APIs retain them.

`POST /api/v1/admin/ota-rooms/closures/reopen/` is a direct alias of
`POST /api/v1/admin/ota-rooms/reopen/`, using the same body and response.
For all rooms of a type use `reopen_all: true` (not `close_all`).

Physical-room deselection capacity guards count only live OTA bookings and
unexpired OTA payment holds, using booked room quantities for each stay date
(check-out excluded). PMS reservations/guests and stale shared DailyInventory
counters do not prevent removing a room from the OTA pool. Operational room
status and PMS assignments are preserved. Actual OTA commitments still reject
an insufficient pool, including when cached daily inventory rows are missing.
The `room_type_count` branch is unchanged.

### Confirmation-only booking notifications

`GET /api/v1/admin/ota-notifications/` only shows `event_type: new` events for
confirmed/checked-in/checked-out bookings, including unread counts. Updated and
cancelled categories remain accepted but return no entries. New OTA notification
creation and push delivery are likewise limited to booking confirmations; queued
historical update/cancel pushes are skipped. Existing records are not deleted.
