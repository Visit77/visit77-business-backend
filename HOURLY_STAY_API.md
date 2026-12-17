# Hourly stay API

Booking-service endpoints under `/api/v1/admin/hourly/` and `/api/v1/public/hourly/`.
Import **HOURLY_STAY.postman_collection.json**. It contains 62 requests with saved response examples, including the alternate 24-hour rate body.

## Deployment

Deploy the Booking service and run:

```sh
python manage.py migrate
```

Migrations 0094 and 0095 add hourly configuration, timestamp reservations and notifications. Migration 0096 adds automatic package names and defaults for existing hotels. Migration 0097 moves currency from packages onto each rate, preserving existing rate currencies. Existing package IDs/configurations are retained; their names are reassigned in ID order. No Core migration is required. The existing Core AYA checkout and verified payment callback integration is reused. Keep the existing pending-booking expiry task running; hourly availability ignores elapsed holds immediately, and hourly booking reads also persist expiry without waiting for that task.

## Authentication and IDs

Admin requests require both headers:

```http
X-Booking-Admin-Key: <configured Booking service key>
X-Booking-Business-ID: 7529
```

The second header is the **Core business ID**. All hotel, room-type, physical-room, package and rate IDs in hourly request bodies are **Booking-service IDs**. Admin booking creation/estimates always use the header's hotel, regardless of a supplied hotel_id. Public booking details use the unguessable public token. Physical room IDs/numbers are omitted from public booking responses.

Body requests use `Content-Type: application/json`. This API does not accept multipart/form-data.

## Setup order

1. Configure physical rooms in Core and sync them first. Hourly setup uses explicit physical room IDs independently of the hotel OTA inventory_mode. Both room_type_count and physical_room OTA modes support hourly packages, rooms, estimates and bookings. No OTA mode change is needed.
2. Each hotel already has empty Time Slot Package A and B. Configure either, or create an additional package (C).
3. Replace its room-type selection.
4. Create its day/night/hourly rates as needed.
5. Enable specific physical rooms for hourly sales.
6. Estimate, create a booking, then record a payment or start AYA checkout.

A room type belongs to one hourly package. All room types in the package share its configured rates and each selected rate supplies its currency. Physical rooms retain their existing OTA flags and may participate in both OTA and hourly sales.

## Package configuration

```http
POST /api/v1/admin/hourly/packages/
```

```json
{}
```

Package creation takes no fields: send `{}` or an empty body. Configure cleaning_minutes/is_active later with PATCH if needed. Currency is supplied on each rate, and is no longer a package field.

`name` is generated and read-only. A new hotel gets **Time Slot Package A** and **Time Slot Package B**, both empty. POST creates **Time Slot Package C**, then D, E, etc. After Z the sequence is AA, BB, CC … ZZ, then AAA, BBB … . A persistent per-hotel counter ensures deletion never reuses an old name. For example, delete A and POST again: the next name is C. Deleting a default package does not recreate it on reads or hotel updates.

A package may be deleted only when it has **no room types and no day/night/hourly rates**. Historical bookings also prevent deletion. Remove its configuration first or deactivate it. `name` in older client requests is ignored; the response always contains the generated name.

Currency is required when creating a Day/Night/Hourly rate and optional on PATCH. Current currency support remains MMK, with positive whole-kyat prices. Estimate and booking use the selected rate currency, which is frozen on the booking. Cleaning buffer defaults to 30 minutes and can be 0–1440 minutes. A booking freezes its selected rate, amount, breakfast flag and cleaning buffer. Later configuration changes do not reprice or shorten existing bookings.

Load the room-type selection before saving:

```http
GET /api/v1/admin/hourly/room-types/?package_id=1
```

`package_id` is required and scoped to the header's hotel. The response includes active room types not assigned to any package plus those already in this package. Types assigned to another package are excluded. Each item contains id (Booking ID), core_room_type_id, name, cover_image_url and is_selected. Use is_selected to pre-check existing selections. This selection does not depend on OTA inventory_mode, booking_enabled or OTA room prices.

GET `packages/1/room-types/` continues to return only the saved room-type selection.

Save additions/removals without replacing unlisted selections:

```http
PUT /api/v1/admin/hourly/room-types/?package_id=1
```

```json
{
  "selected_room_type_ids": [2292],
  "deselected_room_type_ids": [2293]
}
```

POST/PATCH on the same URL also accept this delta body. Package-specific PUT/PATCH `packages/1/room-types/` accepts it too. Added types must be active and belong to the hotel; types assigned to another package cannot be claimed or removed. All IDs must be unique, the two lists disjoint, and at least one list nonempty. Remove enabled hourly physical rooms before detaching a type. Errors reject the whole update without partial additions. Response data echoes the two applied lists. `room_type_ids` replacement remains supported only on the package-specific endpoint and cannot be mixed with delta lists.


```http
PUT /api/v1/admin/hourly/packages/1/room-types/
```

```json
{"room_type_ids": [2292, 2293]}
```

This replaces the selection; PATCH is also accepted. An empty list clears it. A type in another package is rejected. Remove enabled hourly rooms before detaching their room type. Package detail returns room-type objects and all rates.

Used packages cannot be deleted; PATCH `{"is_active": false}` instead. Used rates cannot be deleted, but may be edited for future bookings. Public discovery returns active packages only; disabled public hotel access is respected.

## Day/night rates

```http
POST /api/v1/admin/hourly/packages/1/day-rate/
```

```json
{"currency": "MMK", "start_time": "08:00", "end_time": "17:00", "price": 50000}
```

```http
POST /api/v1/admin/hourly/packages/1/night-rate/
```

```json
{
  "currency": "MMK",
  "start_time": "19:00",
  "end_time": "07:00",
  "price": 60000,
  "breakfast_included": true
}
```

One rate per kind per package. GET/PATCH/DELETE use the same paths. Night windows may cross midnight. Day stays finish later on the same day. Day and night windows cannot overlap. Their prices cover the complete fixed session; start_at must match the configured session start.

Hourly rates are alternative products and may overlap day/night rate windows. Actual physical bookings still cannot overlap.

## Hourly rates: six duration prices

```http
POST /api/v1/admin/hourly/packages/1/hourly-rates/
```

```json
{
  "currency": "MMK",
  "available_24_hours": false,
  "start_time": "08:00",
  "end_time": "17:00",
  "prices": [
    {"hours": 1, "price": 10000},
    {"hours": 2, "price": 15000},
    {"hours": 3, "price": 20000},
    {"hours": 4, "price": 30000},
    {"hours": 5, "price": 35000},
    {"hours": 6, "price": 40000}
  ]
}
```

The response data is:

```json
{
  "id": 3,
  "package_id": 1,
  "kind": "hourly",
  "available_24_hours": false,
  "start_time": "08:00:00",
  "end_time": "17:00:00",
  "currency": "MMK",
  "price": null,
  "breakfast_included": false,
  "prices": [
    {"hours": 1, "price": 10000.0},
    {"hours": 2, "price": 15000.0},
    {"hours": 3, "price": 20000.0},
    {"hours": 4, "price": 30000.0},
    {"hours": 5, "price": 35000.0},
    {"hours": 6, "price": 40000.0}
  ]
}
```

`price` is the total for the selected duration, not a multiplier. Only leading durations below the minimum stay may be omitted. Include every duration from the selected minimum through 6: e.g. [3,4,5,6], [4,5,6] or [1,2,3,4,5,6]. Gaps and missing 6-hour prices are rejected on both create and PATCH. Each duration must be unique, 1–6 hours, with a positive price. It cannot exceed its availability window. PATCH prices replaces the entire duration-price list for that window.

24-hour mode uses:

```json
{
  "currency": "MMK",
  "available_24_hours": true,
  "start_time": null,
  "end_time": null,
  "prices": [
    {"hours": 3, "price": 20000},
    {"hours": 4, "price": 30000},
    {"hours": 5, "price": 35000},
    {"hours": 6, "price": 40000}
  ]
}
```

24 hours means guests may start at any time, not that they can buy a 24-hour stay. Only one hourly rate may exist in this mode. For window mode, multiple windows may exist but cannot overlap, including across midnight. Adjacent windows are allowed. Update/delete individual windows at `hourly-rates/{rate_id}/`.

The full stay must fit inside one selected window. For an 08:00–17:00 window, a 3-hour stay may start no later than 14:00. Cleaning may extend past the sale window, and is still reserved against other bookings.

## Room Quantity screen

```http
GET /api/v1/admin/hourly/room-quantity/
GET /api/v1/admin/hourly/room-quantity/?package_id=1
GET /api/v1/admin/hourly/room-quantity/?room_type_id=2292
```

This is a separate grouped response for Room Quantity cards. Existing flat rooms/ and room-selection/ endpoints retain their behavior. Response data contains:

- hotel_id, timezone and as_of (the instant used for all counts).
- total_hourly_room_count: selected, active physical rooms within the matched package room types, including closed rooms.
- total_closed_room_count: distinct selected physical rooms with an hourly closure active now; overlapping closure records count once. Future closures and operational cleaning/out-of-service statuses are not included in this sales-closure count; operational status is returned on each room.
- total_booking_count: distinct live hourly stays across the selected rooms. One booking occupying multiple rooms counts once. Includes unexpired pending/waiting holds, future/current confirmed stays, and checked-in stays including overdue guests. Canceled/expired/completed and past confirmed stays are excluded.
- room_types: every matched package room type, even if no hourly physical rooms have been added. Empty cards contain rooms=[] and all quantities zero.

Each room-type card includes id (Booking room-type ID), core_room_type_id, name, cover_image_url, core_active, package_id, package_name, package_is_active, hourly_room_count, closed_room_count, booking_count and rooms. Nested rooms include physical ID, number, room_type_id, floor, building, operational status, hourly_enabled/is_selected, is_closed and booking_count. Rooms sort by building/floor (G, 1, 2, …), then room number. Types in inactive packages remain visible for administration and carry package_is_active=false.

Optional package_id/room_type_id filters apply to both the cards and header totals. The count wrapper is the number of returned type cards. Both filters are scoped to the header hotel. OTA inventory_mode does not restrict this screen. Postman includes the complete grouped response and a package-filtered example.

## Physical rooms and closures

```http
GET /api/v1/admin/hourly/room-selection/?room_type_id=2292
POST /api/v1/admin/hourly/rooms/
```

```json
{"physical_room_ids": [101, 102]}
```

Two GET endpoints serve different screens:

- GET `rooms/?room_type_id=2292` returns only enabled hourly physical rooms whose room types are attached to hourly packages. Omitting room_type_id returns all enabled rooms for the hotel. Use this for the configured room list.
- GET `room-selection/?room_type_id=2292` returns all active physical rooms of that type, both selected and unselected. Use this for the checkbox selection screen. `is_selected` and `hourly_enabled` identify saved selections.

Both return room number, room type, floor, building, operational status and closure flag. Use GET to load checkbox selections and PUT on the same `room-selection/` endpoint to save them.

Save additions and removals in one atomic request:

```http
PUT /api/v1/admin/hourly/room-selection/?room_type_id=2292
```

```json
{
  "selected_room_ids": [101, 102],
  "deselected_room_ids": [211]
}
```

POST also accepts these two lists. Existing PUT/POST rooms/ remains compatible. selected_room_ids adds/enables rooms; deselected_room_ids removes/disables rooms. IDs not included are unchanged. IDs must belong to the header hotel and, if supplied, the query room type. Both lists must be unique and disjoint, with at least one ID in total. Additions require active rooms with a room type attached to an hourly package. Active bookings (including overdue checked-in stays) and cleaning buffers prevent removal. Any validation failure rolls back the complete request, including additions. Response data echoes the two applied lists. Existing POST physical_room_ids remains add-only.
 DELETE `rooms/{physical_room_id}/` disables hourly sales without deleting the physical room or changing OTA configuration. Active bookings/buffers prevent removal.

```http
POST /api/v1/admin/hourly/closures/
```

```json
{
  "physical_room": 101,
  "start_at": "2026-12-18T13:00:00+06:30",
  "end_at": "2026-12-18T17:00:00+06:30",
  "note": "Hourly sales closed"
}
```

Omit start_at to close now; set end_at=null to close until reopened. GET/PATCH `closures/{id}/` reads/edits it; DELETE marks it inactive to reopen. Closing a period occupied by an existing hourly booking or its buffer returns 400 with conflicting booking IDs. Existing bookings are never silently canceled.

Hourly closures affect hourly sales only. Existing shared PhysicalRoomBlock records and operational out-of-service/cleaning states also block hourly sales. Use a shared block for hotel maintenance affecting OTA/PMS too.

## Estimate and booking

```http
POST /api/v1/public/hourly/estimate/
```

```json
{
  "hotel_id": 5,
  "package_id": 1,
  "room_type_id": 2292,
  "rate_type": "hourly",
  "hourly_rate_id": 3,
  "start_at": "2026-12-18T09:00:00+06:30",
  "duration_hours": 3,
  "quantity": 1
}
```

All timestamps must include a timezone offset and use minute precision. Hotel timezone determines daily windows, night rollover and date filters. No end_at or price is accepted from the client for calculation. The server derives both. An unavailable interval returns 400 with the available room count in the validation message.

Use rate_type `day` or `night` for fixed sessions; hourly_rate_id and duration_hours are only required for `hourly`.

To create, POST the same selection plus contact_name, contact_phone, optional contact_email/special_request to `/api/v1/public/hourly/bookings/`. Admin equivalents are `/admin/hourly/estimate/` and `/admin/hourly/bookings/`. Only admin may additionally send `physical_room_ids`; the unique ID count must equal quantity and every room must be available.

Creation locks and reserves actual physical rooms through stay end plus cleaning buffer. It also preserves capacity for OTA/PMS bookings awaiting physical assignment. OTA/PMS room assignments and new overnight holds check hourly conflicts. OTA/PMS dates are converted using the hotel's normal check-in/check-out times. A morning hourly stay can coexist with a later overnight arrival if the stay and buffer finish before that arrival.

Optional `Idempotency-Key` prevents duplicate creation per hotel. Replaying it returns the original booking; change it when creating a different booking. Payment holds use BOOKING_HOLD_MINUTES (default 15), capped at the hourly start time. Checking a quote does not hold inventory.

## Payment and lifecycle

```text
pending_payment -> waiting_payment -> confirmed -> checked_in -> checked_out
       |                  |
       +---- expired -----+

pending_payment / waiting_payment / confirmed -> canceled
```

Public checkout:

```http
POST /api/v1/public/hourly/bookings/{public_token}/aya-payment/
```

```json
{"channel": "", "method": ""}
```

Returns `data.booking` with hourly datetime fields and `data.checkout` from the existing Core AYA gateway. A retry does not extend the hold. Poll GET `/public/hourly/bookings/{public_token}/` while waiting; stop on confirmed/expired/canceled. The existing Core verified callback `/admin/payments/core-success/` supports hourly booking IDs. The hourly-only alias is `/admin/hourly/payments/core-success/`. Both use the existing Core payload contract and duplicate provider-reference handling. A verified late payment can restore inventory only while the start is still future and sufficient rooms remain; otherwise it returns a reconciliation error instead of displacing another booking.

Admin cash/MMQR/other payments:

```http
POST /api/v1/admin/hourly/bookings/{booking_id}/payments/
```

```json
{"amount": 20000, "provider": "cash", "provider_reference": ""}
```

A successful positive deposit/full payment confirms the booking. Overpayment is rejected. Check-in requires a confirmed booking inside its stay interval and ready assigned rooms. Check-out requires checked-in status and no outstanding balance. With cleaning_minutes=0, check-out sets rooms to vacant and releases them immediately, without a ready call. With a positive buffer, check-out sets rooms to cleaning; its actual time plus the frozen cleaning buffer controls release. POST `/admin/hourly/rooms/{physical_room_id}/ready/` marks a cleaned room vacant, without shortening an existing buffer. Overdue checked-in stays continue blocking the room until checkout.

Cancel endpoints release hourly inventory and do not automatically refund money. Financial refund policy/commission is not inferred from the overnight OTA product. Hourly prices currently become the booking/invoice total directly, with no automatic additional OTA tax or commission. Hourly revenue is separate from OTA remittance calculations.

## Lists and operational APIs

| Method | Admin path under `/api/v1/admin/hourly/` | Behavior |
|---|---|---|
| GET | packages/, packages/{id}/ | Package list/detail |
| POST/PATCH/DELETE | packages/ or packages/{id}/ | Create/update/delete unused package |
| GET/PUT/PATCH | packages/{id}/room-types/ | Read/replace room types |
| GET/POST/PATCH/DELETE | packages/{id}/day-rate/, night-rate/ | Fixed-session rates |
| GET/POST | packages/{id}/hourly-rates/ | List/create hourly windows |
| GET/PATCH/DELETE | packages/{id}/hourly-rates/{rate_id}/ | Window detail/update/delete |
| GET | room-quantity/ | Package room-type cards, nested hourly rooms and totals |
| GET | room-selection/, rooms/, rooms/{physical_room_id}/ | Existing/enabled physical rooms |
| PUT | room-selection/ | Save room additions/removals |
| POST | rooms/ | Enable physical rooms |
| DELETE | rooms/{physical_room_id}/ | Disable hourly room |
| POST | rooms/{physical_room_id}/ready/ | Mark cleaned room ready |
| GET/POST | closures/ | List/create hourly closures |
| GET/PATCH/DELETE | closures/{id}/ | Detail/edit/reopen |
| GET or POST | availability/ | Same validated selection/result as estimate |
| POST | estimate/ | Calculate selected stay |
| GET/POST | bookings/ | List/create |
| GET | bookings/{booking_id}/ | Detail |
| POST | bookings/{booking_id}/payments/ | Manual payment |
| POST | bookings/{booking_id}/check-in/, check-out/, cancel/ | Lifecycle actions |
| GET | guests/ | One guest-contact booking summary per stay |
| GET | room-board/ | Booking intervals with physical rooms for timeline display |
| GET | revenue/ | Hourly booking count and payment/refund totals by currency |
| GET/POST | notifications/ | List / mark all read |
| GET/POST | notifications/{id}/ | Detail / mark read |

Booking, guest and board lists support search (booking-code substring/suffix, contact name/phone/email), status, date_from/date_to. They sort start_at descending, then ID descending. Date filters use hotel-local start dates. Revenue supports date_from/date_to using stay start date, and includes actual recorded payments less recorded refunds. Notifications support unread=true and are ordered newest first; events include new_booking, payment_received, check_in, check_out, canceled and expired. Notifications are stored in-app; this feature does not send hourly email/SMS using overnight templates.

List pagination is optional: omit limit and offset to get all; otherwise limit is 1–100 and offset is a **1-based page number**, matching the existing Booking API convention. Paginated responses include count (total), returned_count, limit and offset.

Public endpoints:

```http
GET  /api/v1/public/hourly/hotels/{hotel_id}/packages/
GET  /api/v1/public/hourly/availability/
POST /api/v1/public/hourly/estimate/
POST /api/v1/public/hourly/bookings/
GET  /api/v1/public/hourly/bookings/{public_token}/
POST /api/v1/public/hourly/bookings/{public_token}/aya-payment/
POST /api/v1/public/hourly/bookings/{public_token}/cancel/
```

## Postman usage

Set booking_base_url, booking_admin_key, core_business_id, hotel_id, room_type_id and physical_room_id. Set a future start_at, stay_date and closure dates before sending. Package/rate/closure/booking creation responses save their IDs into collection variables. A pre-request script encodes start_at for GET query parameters and generates an idempotency key if missing. Clear/change hourly_idempotency_key for a new booking.

Use requests in business-flow order. This collection is a reference, not an unconditional collection runner: deactivate/delete, alternative rate modes, manual cash payment, AYA checkout, check-in and cancel are alternative operations with real state requirements. Saved examples use illustrative IDs/dates. Each request includes a response example; the AYA checkout payload varies with the existing gateway and the verified callback example is explicitly abridged.
