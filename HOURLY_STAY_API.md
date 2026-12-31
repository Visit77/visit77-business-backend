# Hourly stay API

Booking-service endpoints under `/api/v1/admin/hourly/` and `/api/v1/public/hourly/`.
Import **HOURLY_STAY.postman_collection.json**. It contains 66 requests with saved response examples, including the alternate 24-hour rate body.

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

Configuration body requests use `Content-Type: application/json`. Hourly estimate and booking creation (public and admin) additionally accept `multipart/form-data` and `application/x-www-form-urlencoded`; see the form-data section below.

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
- total_booking_count: distinct hourly bookings across the selected rooms whose status is confirmed, checked_in, or checked_out. One booking occupying multiple rooms counts once. The same status rule applies to every room-type and physical-room booking_count. Pending/waiting holds and canceled/expired bookings are excluded. Completed checked_out and past confirmed bookings remain included, matching the booking-list default status set; no stay-end or hold-expiry filter applies to this count.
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

## Date-free discovery of hourly-stay hotels

```http
GET /api/v1/public/hourly/hotels/
GET /api/v1/public/hourly/hotels/?kind=day
GET /api/v1/public/hourly/hotels/?kind=night
GET /api/v1/public/hourly/hotels/?kind=hourly
```

No date/time is required. A hotel appears only when it is active/public-booking-enabled, has subscription package ota or ota_pms, and has an active hourly package with at least one active linked room type, enabled active physical room and valid day/night/hourly rate. Empty default packages alone do not qualify. Only one kind is necessary; all three are not required.

Each hotel is a live Core directory card: id is the directory post ID, booking_hotel_id is the Booking hotel ID. Cards additionally include core_business_id, available_kinds, room_type_count, from_prices and refundable=false. from_prices contains the lowest configured offer per kind/currency, including its duration/time window. Optional kind limits hotels to those offering that kind while retaining their full catalog summary. q, core_business_ids and limit/offset work as on search.

Root availability_calculated=false distinguishes discovery from dated availability: temporary occupancy/closures do not remove the hotel's service catalog. The client must select kind/date (and hourly time/duration) and call availability/ to check real vacancy. core_business_ids contains all matching IDs before pagination for Core directory integration.

Public availability search, package discovery, estimate and new booking creation also require ota or ota_pms; free and PMS-only hotels cannot bypass the minimum through a direct hotel ID. This subscription rule is independent of OTA inventory_mode: count mode is still supported for hourly sales. Hotel-admin setup/private operations and access to existing booking tokens are unaffected.

## Availability search (separate from booking)

Search discovery no longer requires hotel/package/room-type/rate IDs. GET/POST availability/ accepts kind + date; hourly also requires start_time and duration_hours.

```http
GET /api/v1/public/hourly/availability/?kind=day&date=2026-12-21
GET /api/v1/public/hourly/availability/?kind=night&date=2026-12-21
GET /api/v1/public/hourly/availability/?kind=hourly&date=2026-12-21&start_time=13:00&duration_hours=3
GET /api/v1/public/hourly/hotels/5/availability/?kind=hourly&date=2026-12-21&start_time=13:00&duration_hours=3
```

Day/night derive session start/end from each package's configured rates; overnight end is on the next day. Hourly uses the requested duration and complete stay must fit its configured window. Dates and start_time are interpreted in each hotel's timezone. kind is day, night or hourly; quantity defaults to 1. Optional filters: hotel_id (Booking ID), core_business_ids (CSV for GET / integer array for POST), q (hotel name/address), limit and offset (existing 1-based page convention).

Response data is an array of matching hotels, each containing Booking id, core_business_id, name, cover_image_url, address, timezone, room_types and from_prices (minimum selected unit price per currency). Room types include descriptive Core snapshot fields (photos, beds, room views, amenities/facilities, area and guest capacity), package information, refundable=false, cancellation_policy, available_room_count, matched_rate_id, selected_offer, booking_selection and all configured rates under rates.day, rates.night, rates.hourly. The selected offer's availability applies to the requested kind/time/duration; other rates are descriptive options, so search/estimate again when changing kind, date or duration.

Root count is total matching hotels. Root search echoes the applied search, total_room_type_count counts all matching types, and core_business_ids lists matching Core IDs before pagination. Use those IDs with the existing Core country/city/nearby directory filtering, or pass the already-filtered Core IDs into this search. No geolocation/country policy is duplicated in Booking search.

Search is read-only: it neither creates a booking nor holds a room. Room availability is batched across candidate types and checked against hourly reservations, OTA/PMS physical assignments, unassigned overnight capacity, hourly closures, shared maintenance blocks and operational room states. OTA count allotments remain independent. Inactive packages, inactive Core room types, public-disabled hotels and hotels below the OTA subscription minimum are omitted. Absence of offered duration, a full interval or past session produces no matching result. Invalid input returns 400.

The hotel's available room list uses the same per-hotel availability path above. Admin GET/POST /api/v1/admin/hourly/availability/ accepts the same kind/date inputs but is always scoped to the header hotel. estimate/ still accepts a precise selected rate and is not a discovery endpoint. The former availability/ estimate-shaped input is replaced by this search contract.

Take a result's booking_selection object directly into POST public/hourly/estimate/. Add contact_name/contact_phone/contact_email and POST public/hourly/bookings/ to create. Server recalculates and locks actual availability at creation; search availability is not a reservation guarantee.

All hourly Day/Night/Hourly products are non-refundable. Rate/catalog/estimate/booking responses explicitly show refundable=false and Non-refundable policy. New bookings freeze that policy; refunds are rejected by the shared payment service for all source=hourly bookings, including older ones. Cancellation still releases inventory, without refunding payment.

## Estimate and booking

```http
POST /api/v1/public/hourly/estimate/
```

```json
{
  "core_business_id": 7529,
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

## Multiple guests (same fields as OTA)

Both admin/public POST hourly/bookings/ accept an optional guests array in addition to the existing selection/contact fields:

```json
{
  "guests": [
    {
      "name": "Kyaw Kyaw",
      "phone": "09123456789",
      "email": "guest@example.com",
      "nationality": "Myanmar",
      "nrc_number": "12/ABC(N)123456",
      "is_primary": true
    },
    {
      "name": "Ma Hla",
      "phone": "09987654321",
      "email": "hla@example.com",
      "passport_number": "P123456",
      "is_primary": false
    }
  ]
}
```

Each guest requires name. Optional fields: phone, email, nationality, nrc_number, passport_number, identity_type, identity_number and is_primary. At most one primary guest is accepted; if none is marked, the first supplied guest becomes primary. Omitting guests or sending [] creates one primary guest from contact_name/contact_phone/contact_email. Contact remains the booking contact even when the staying guests are different people.

Guests are saved using the existing booking Guest model and hotel-scoped GuestProfile resolution, with the same identity fields as OTA. The complete create transaction includes room holds, guest records and invoice; invalid guest input saves nothing. Replaying the Idempotency-Key returns the original guest records without duplicates.

Hourly create/detail/list/action responses contain guest_count and guests, serialized with the existing GuestSerializer (IDs, profile ID, name/contact/identity fields, primary flag and documents). Historical hourly bookings that never stored guest records retain guests=[] and their separate contact fields. Hourly guests/ remains one booking row per stay, with the complete guests array; booking/guest searches also match individual guest names, phones and emails without duplicate booking rows. Postman admin/public create examples include two guests and saved responses include the full guest objects.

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

Cancel endpoints release hourly inventory and do not automatically refund money. Hourly bookings are non-refundable and the shared refund service rejects refund attempts. Commission is not inferred from the overnight OTA product. Hourly prices currently become the booking/invoice total directly, with no automatic additional OTA tax or commission. Hourly revenue is separate from OTA remittance calculations.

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
| GET or POST | availability/ | Search by kind/date and hourly time/duration |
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

Booking, guest and board lists support search (booking-code substring/suffix, contact or individual guest name/phone/email), status, date_from/date_to. They sort start_at descending, then ID descending. Date filters use hotel-local start dates. Revenue supports date_from/date_to using stay start date, and includes actual recorded payments less recorded refunds. Notifications support unread=true and are ordered newest first; events include new_booking, payment_received, check_in, check_out, canceled and expired. Notifications are stored in-app; this feature does not send hourly email/SMS using overnight templates.

List pagination is optional: omit limit and offset to get all; otherwise limit is 1–100 and offset is a **1-based page number**, matching the existing Booking API convention. Paginated responses include count (total), returned_count, limit and offset.

Public endpoints:

```http
GET  /api/v1/public/hourly/hotels/
GET  /api/v1/public/hourly/hotels/{hotel_id}/packages/
GET  /api/v1/public/hourly/availability/
GET  /api/v1/public/hourly/hotels/{hotel_id}/availability/
POST /api/v1/public/hourly/estimate/
POST /api/v1/public/hourly/bookings/
GET  /api/v1/public/hourly/bookings/{public_token}/
POST /api/v1/public/hourly/bookings/{public_token}/aya-payment/
POST /api/v1/public/hourly/bookings/{public_token}/cancel/
```

## Postman usage

Set booking_base_url, booking_admin_key, core_business_id, hotel_id, room_type_id and physical_room_id. Set a future start_at, stay_date and closure dates before sending. Package/rate/closure/booking creation responses save their IDs into collection variables. A pre-request script encodes start_at for GET query parameters and generates an idempotency key if missing. Clear/change hourly_idempotency_key for a new booking.

Use requests in business-flow order. This collection is a reference, not an unconditional collection runner: deactivate/delete, alternative rate modes, manual cash payment, AYA checkout, check-in and cancel are alternative operations with real state requirements. Saved examples use illustrative IDs/dates. Each request includes a response example; the AYA checkout payload varies with the existing gateway and the verified callback example is explicitly abridged.


### Directory-format hourly hotel discovery

`GET /api/v1/public/hourly/hotels/?limit=20&offset=1&seed=555`

Booking finds eligible hourly hotel business IDs; Core `/blog/directory/` renders
those IDs using the real directory serializer and existing visibility/country rules.
Deploy both Core and Booking changes together. Core now accepts an optional JSON
`business_ids` array on directory requests (empty means no results), applied before
ordering, top-list extraction and pagination. Core must be reachable through CORE_BASE_URL.

The response retains the directory envelope: `data`, `count` (returned cards),
`total_counts`, `top_list`, `seed`. The first call may omit seed; reuse the returned
seed for subsequent pages. Random ordering retains directory commercial priority
groups. `offset` is a 1-based page number. Both top_list and data cards include
`booking_hotel_id`, `core_business_id`, `available_kinds`, `from_prices`,
`room_type_count`, `refundable`. Directory `id` remains the **post ID**; use
`booking_hotel_id` in hourly hotel endpoints. Existing directory image, business,
address, rating and user flag fields are preserved. Core failures return 502.
This discovery endpoint uses directory pagination; the generic Booking list
`returned_count` contract does not apply here. Date/time availability is unchanged.


### Core directory hourly filters

POST `/blog/directory/` accepts Boolean body filters:
`hourly_available` (legacy spelling `hourly_avilable` also accepted), `day`,
`night`, `hourly`. `hourly_available=true` includes hotels offering any hourly-stay
kind. `day=true` selects day-stay hotels, etc. Multiple true kinds use OR;
false kind flags are unselected. `hourly_available=false` excludes all eligible
hourly-stay hotels and cannot be combined with a true kind flag. These are
configured-service filters, not date/time vacancy checks. Directory visibility,
country restrictions, seeded ordering and pagination remain in effect.

Core calls authenticated POST `/api/v1/admin/hourly/hotel-ids/` with
`business_ids` and optional `kinds` array. Booking returns
`data.hourly_business_ids` directly from its catalog without calling Core.
Both services must be deployed for these directory filters.


### Test-city directory visibility

Core OTA/hourly directory filters and business-ID scoped hourly hotel cards hide
Test City (999999, including business branches) from anonymous and ordinary users.
Authenticated users with `is_staff=true` can see those cards. Send the staff Core
access token as `Authorization: Bearer ...`; the hourly hotel discovery bridge
forwards that caller token to Core. No client-side staff query flag is accepted.
Other directory eligibility and country rules still apply.


### Dated hourly availability in Core directory

POST `/blog/directory/?limit=20&offset=1&seed=555`:

```json
{
  "category_id": 1,
  "hourly_available": true,
  "day": false,
  "night": false,
  "hourly": true,
  "kind": "hourly",
  "date": "2026-12-25",
  "start_time": "13:00",
  "duration_hours": 3,
  "quantity": 1
}
```

With nonempty date/time selection, Core requests Booking's real hourly availability
before directory ordering/pagination. Only hotels with a matching rate and sufficient
available physical rooms are returned. Closures, holds, existing bookings and cleaning
buffers use the same rules as public hourly availability. Search does not hold rooms.
Date and time are interpreted in each hotel's timezone; times use 24-hour HH:MM.
Kind must match selected Boolean kind flags; dated search requires one kind.
Hourly requires date, start_time and duration_hours (1–6); day/night require date
and use their configured session times (omit hourly time/duration).
Omitting date/time/duration, or leaving all three empty, retains the date-free service
catalog. Partially filled selections return 400. Directory response fields, staff test-city
visibility, country rules and seed remain unchanged. Deploy Core and Booking together.


### Single / selected / all hourly room closures

POST `/api/v1/admin/hourly/closures/` with the usual hotel-admin headers:

```json
{
  "room_type_id": 2292,
  "close_all": false,
  "physical_room_ids": [101, 102],
  "closure_mode": "scheduled",
  "start_date": "2026-12-25",
  "end_date": "2026-12-27",
  "note": "Maintenance"
}
```

- Single room: replace physical_room_ids with `physical_room: 101`.
- All currently enabled hourly rooms of a type: `close_all: true` plus
  `room_type_id`, omit physical room IDs. Newly enabled rooms later are unaffected.
- Close now: `closure_mode: "close_now"`, no dates; immediate and indefinite.
- Scheduled: both dates required, inclusive, midnight boundaries in hotel timezone.
- Batch returns 201 with `data` array of closure objects, one ID per physical room.
- Only active hourly-enabled rooms from the authenticated hotel can be selected.
  Optional room_type_id also constrains selected rooms. Empty, duplicate, foreign or
  disabled selections are rejected. Active overlapping closures and live booking /
  hold / cleaning-buffer conflicts reject the entire batch; no partial changes.
- GET closures and PATCH/DELETE closures/{id}/ remain supported; DELETE reopens
  that room's closure. Existing single-room timestamp payloads using
  physical_room/start_at/end_at remain compatible and return a single object.
  Hourly closures are independent of OTA inventory mode and OTA sale flags.


Day/night search ignores `start_time` and `duration_hours` entirely, including
blank or invalid leftover values. This applies to GET/POST public and admin
hourly availability, Core directory dated search, and its internal hotel-ID lookup.
The configured day/night session times remain authoritative. Hourly kind still
requires and validates both fields. Date/kind/quantity validation is unchanged.


### Day stay after the session has started

A running Day Stay remains bookable until its configured end in hotel timezone.
For an 08:00–17:00 session searched at 16:21 today, availability returns
16:21–17:00 at the full configured day price. No prorating is applied. Estimate
and booking creation revalidate and advance a stale start to the current time;
the end stays fixed at 17:00. Vacancy is checked only for the remaining stay plus
cleaning buffer. At or after 17:00 no new day stay can be created. Future sessions
retain their configured start. Day payment holds last up to the usual payment
hold duration, capped at session end for an immediate stay. Directory dated
search uses this same Booking availability behavior. Night and hourly rules remain
unchanged. Deploy the Booking service for this change.


### Date-free public hourly room-type catalog

GET `/api/v1/public/hourly/room-types/?business_id=7536`

business_id is the required Core business ID. Lists active core room types linked
to active hourly packages with at least one active hourly-enabled physical room.
Occupancy, hourly closures, current time and booking_enabled (overnight OTA) do not
remove catalog entries. Packages without rates still show their configured rooms.
Public hotel rules require an active OTA/OTA+PMS hotel with public booking enabled.

Response data is an object with hotel (same PublicHotelSerializer as OTA), active hotel meal_plans, room_types array, availability_calculated=false, and availability_url. Room types include Booking id, core_room_type_id,
hotel_id, core_business_id, descriptive fields/images/beds/views/amenities/capacity,
package_id/name, hourly_enabled=true, hourly_room_count (configured rooms, not
vacancy), rates.day, rates.night, rates.hourly, and non-refundable policy.
Day/night rates are null if unconfigured; hourly rates are an array.
Optional limit/offset use the usual 1-based Booking pagination. No date/time inputs,
selected_offer, booking_selection or available_room_count are returned. Call dated
availability separately before estimating/booking.


Hourly room-type catalog envelope matches the OTA room-type catalog: data.hotel,
data.meal_plans, data.room_types, data.availability_calculated=false,
data.availability_url. The URL points to /api/v1/public/hourly/hotels/{hotel_id}/availability/
where hotel_id is the Booking hotel ID. Add kind/date (and hourly time/duration) to
that URL when searching. Existing root count/limit/offset/returned_count describe
room-type pagination, not the number of envelope keys. Room details and hourly
rates remain in data.room_types; no vacancy calculation is performed.


Public hotel-scoped hourly availability now uses the Core business ID in the path:
`/api/v1/public/hourly/hotels/7536/availability/?kind=day&date=2026-12-25`.
This replaces the previous Booking hotel ID path semantics, with no ambiguous ID
fallback. Room-type catalog availability_url uses the Core business ID as well.
The other package/booking IDs and response hotel id fields are unchanged.
GET/POST are supported; the path forces hotel scope even when a different hotel_id
is supplied in query/body. Existing public eligibility checks still apply.


### Single-hotel hourly availability response

GET/POST `/api/v1/public/hourly/hotels/{core_business_id}/availability/` uses the
same hotel envelope as the room catalog: data.hotel, data.meal_plans,
data.room_types, data.availability_calculated=true and data.availability_url.
Room types retain selected_offer, booking_selection, matched_rate_id,
available_room_count and all configured hourly/day/night rates. Empty results
retain hotel/meal_plans with room_types=[] and count=0. Root count and optional
limit/offset/returned_count refer to room types; search metadata remains at root.
The general multi-hotel /public/hourly/availability/ response is unchanged.


### Per-room online-sale status and selective reopen

Each hourly physical room can have only one unexpired active close condition,
even when two schedules would not overlap. Reopen the previous condition before
creating another. Expired schedules no longer affect status or block new conditions.

GET `/api/v1/admin/hourly/rooms/?room_type_id=2292` lists enabled rooms.
GET `/api/v1/admin/hourly/rooms/{physical_room_id}/` reads one room.
GET `/api/v1/admin/hourly/rooms/?room_type_id=2292&reopen=true` lists only rooms
with close-now or scheduled conditions, including future schedules.
Room selection and room-quantity nested physical rooms carry the same fields:

```json
{
  "id": 101,
  "close_status": "scheduled_close",
  "has_close_condition": true,
  "closure_id": 12,
  "close_condition": {
    "id": 12,
    "closure_mode": "scheduled",
    "start_at": "2026-12-25T00:00:00+06:30",
    "end_at": "2026-12-28T00:00:00+06:30",
    "start_date": "2026-12-25",
    "end_date": "2026-12-27",
    "note": "Maintenance"
  }
}
```

close_status is available_now / close_now / scheduled_close. This describes hourly
online-sale configuration, not physical occupancy; operational status is separate.
is_closed retains whether the condition is effective now. Room quantity
closed_room_count and total_closed_room_count now include future schedules too.

POST `/api/v1/admin/hourly/closures/reopen/`:
`{"room_type_id":2292,"physical_room_ids":[101,102]}` or
`{"room_type_id":2292,"reopen_all":true}`.
The selected rooms' active conditions are deactivated atomically, including future
schedules, and no longer block sales. Records remain inactive for history.
Response data: reopened_room_ids and reopened_room_count. Other rooms are unchanged.
Invalid/foreign room IDs reject the whole selection. Existing closure create API
still supports single, specific or all physical rooms with close_now or scheduled.


Close Online Sale selection: GET /api/v1/admin/hourly/rooms/?room_type_id=2292&close=true
returns only enabled rooms with no active unexpired close condition. Both close-now
and future scheduled rooms are excluded. Reopen uses reopen=true instead; sending
both true returns 400. This pre-date list reflects online-sale configuration;
existing booking/hold conflicts are checked against the selected closure interval
on POST closures/. Select All in this filtered UI can submit physical_room_ids
containing the returned IDs. Root pagination/count apply after filtering.


### Directory hotel-card hourly price summaries

Core directory requests with hourly_available=true, day/night/hourly=true or kind
include hourly_stay_rates on normal and top-list cards. Each of day/night/hourly
is a single minimum configured offer object (null when unavailable).
Day/night entries contain price, currency, start_time/end_time and duration_hours.
Hourly entries use the shortest offered duration first, then lowest total price for
that duration: minimum_hours, duration_hours, price, currency, available_24_hours,
start_time/end_time (null for 24-hour availability). Prices are total session prices,
not prices per hour. Summaries describe configured offers; dated vacancy still uses
the directory search filter and actual booking price comes from estimate.
Core calls authenticated POST /api/v1/admin/hourly/rate-summaries/ with business_ids
in bulk for returned cards. Both Core and Booking deployments are required.

Directory hourly_stay_rates.day/night/hourly are single objects, not arrays; missing kinds are null.


### Directory prices for a dated search

When date/time selection is provided, hourly_stay_rates contains only the selected
kind, using the minimum available matching selected_offer. Other kinds are null.
Hourly price matches requested duration (not the configured minimum-hour price).
Entries include price (total for requested quantity), unit_price, quantity,
duration_hours, start_at/end_at, start_time/end_time, room_type_id, package_id,
availability_calculated=true. Day/night use the selected date's real session and
remaining Day Stay behavior. Occupied/closed rooms are excluded from price selection.
Without dated selection (all date/time/duration empty), configured summaries remain
unchanged. Core forwards the validated selection to the internal rate-summaries
endpoint; deploy both services. Re-estimate at checkout because inventory can change.


### Unified directory hourly summary contract

minimum_hours is removed. Both catalog and calculated summaries use duration_hours:
minimum offered duration without a search, requested/actual duration with a search.
Both include availability_calculated (false/true), available_24_hours, start_time,
end_time. start_time/end_time always describe the configured rate window; both are
null for 24-hour hourly rates, even after a dated search. Actual searched stay times
are in start_at/end_at (null without a search). Other shared fields: price,
unit_price, quantity, currency, kind, room_type_id, package_id. Catalog IDs are null.

Hourly availability search now returns available_rooms (integer count), replacing available_room_count in room_types and selected_offer. Estimate/create internal quote fields are unchanged.

GET /api/v1/admin/hourly/room-selection/?room_type_id=2292&is_selected=false returns only active physical rooms not yet enabled for hourly. is_selected=true returns selected rooms; omit to return both. Filtering happens before pagination; invalid Boolean values return 400.

## Multiple room types in one hourly booking

Public and admin `POST hourly/estimate/` and `POST hourly/bookings/` accept the OTA-style `rooms[]` selection below. Adult/children counts are not required. Booking creation additionally takes the existing contact fields and optional `guests[]`. Send the same guests to estimate and create when charges depend on guest count.

```json
{
  "core_business_id": 7529,
  "rate_type": "hourly",
  "start_at": "2027-01-15T13:00:00+06:30",
  "duration_hours": 3,
  "rooms": [
    {"package_id": 1, "room_type_id": 2292, "hourly_rate_id": 3, "quantity": 2},
    {"package_id": 1, "room_type_id": 2293, "hourly_rate_id": 3, "quantity": 1}
  ]
}
```

Each row selects one distinct room type. Maximum total quantity is 20. Use one common stay kind, interval and currency; selected day/night rates must resolve to identical session times. Do not combine `rooms[]` with the legacy top-level package/type/rate/quantity fields. Legacy single-type requests remain supported. Admin requests may include `physical_room_ids` inside each row; public requests may not.

All requested rooms are reserved atomically: an unavailable row rejects the entire booking. One booking has one invoice and one payment for the combined room amount. Hourly stays do **not** use the hotel's normal OTA or PMS invoice-charge configuration. Dedicated hourly OTA/PMS charges will be separate features; neither is configured yet. Currently `service_charge_total` and `tax_total` are zero, `invoice_charges` contains empty `taxes` and `service_charges` arrays, and `summary_items` contains room entries only. Existing currency rounding still applies.

For example, three rooms at MMK30,000 each produce room total and grand total of MMK90,000, even if the hotel has normal OTA/PMS taxes or service fees configured. Guest-count and per-room charge rules from those configurations do not apply. The shared invoice create/reprice helpers also bypass normal OTA/PMS configuration for hourly-source bookings. Previously stored booking totals, invoice snapshots and payment amounts are preserved; this change does not retroactively reprice them. Explicit manually entered invoice charges are not removed by this configuration guard.

Public multi-type booking responses expose per-type `rooms[]`; `booking_rooms[]` also carries the frozen selections. Admin `rooms[]` continues to identify allocated physical rooms. Responses include the shared invoice representation, charge groups and descriptions. Invoice and receipt PDFs show actual session dates/times and each room type's quantity and price. Existing AYA checkout, confirmation, hold restoration and check-in/out operate on the entire booking. These bookings remain non-refundable.

Import the collection folder **Hourly multiple room types - OTA style rooms[]** for estimate/create/detail requests with complete saved JSON responses. Set `second_room_type_id` and existing package/rate/start variables before sending. The existing public AYA payment request pays this booking's full invoice.

No additional database migration is required for this change. Selections are frozen in the existing hourly stay rate snapshot.


### Business identifier for hourly estimate/create

Use `core_business_id` in public hourly estimate and booking request bodies, matching OTA. The service resolves it to the active Booking hotel internally. `hotel_id` remains a legacy alias; supplying conflicting identifiers returns 400. Unknown/inactive businesses return 404. Admin estimate/create always use the authenticated `X-Booking-Business-ID` header scope, overriding body identifiers. Estimate and booking responses include `core_business_id` alongside the existing `hotel_id`.

Public hourly estimate success responses include `data.can_create_booking: true` for every stay kind (day, night and hourly). This flag adds no eligibility check; existing quote validation and availability checks still apply.

Room entries in `summary_items` use compact labels: `1 x 3 hrs (Deluxe)`, `2 x Day Stay (Single)`, or `3 x Night Stay (Deluxe)`. New estimates and bookings use this format; existing stored booking snapshots retain their original labels. Full stay timestamps remain in the selection fields. Room-charge display descriptions use the compact invoice format below.

Estimate and booking responses additionally expose `check_in_date` (`YYYY-MM-DD`), `start_time` and `end_time` (24-hour `HH:mm:ss`) in the hotel timezone. These are separate display fields; `start_at` and `end_at` retain their existing values and formats. Overnight end time may be earlier than start time; use `end_at` for the actual checkout date. Newly quoted per-type selections include these fields too.


## OTA-style form-data for hourly estimate and booking creation

Both public and admin hourly `estimate/` and `bookings/` POST endpoints accept JSON, `multipart/form-data`, and `application/x-www-form-urlencoded`. JSON remains supported unchanged. For multipart, let Dio/Postman generate the Content-Type boundary.

Use singular `room[0][...]` / `guest[0][...]` as in OTA, or plural `rooms[0][...]` / `guests[0][...]`. Indexes start at zero and must be consecutive. The following fields describe two room types in one night-stay booking:

```text
core_business_id: 7566
rate_type: night
start_at: 2027-01-15T17:00:00+06:30
contact_name: Guest
contact_phone: 555
contact_email:
special_request:
guest[0][name]: Guest
guest[0][phone]: 555
guest[0][email]:
guest[0][is_primary]: true
room[0][package_id]: 39713
room[0][room_type_id]: 193
room[0][quantity]: 1
room[1][package_id]: 39713
room[1][room_type_id]: 194
room[1][quantity]: 3
```

Use actual Booking-service package/type IDs enabled for the business. Availability and shared-session requirements still apply. For an hourly rate, include shared `duration_hours` and each `room[i][hourly_rate_id]`.

Alternatively, send `rooms` and `guests` as JSON-encoded array strings in text form fields. Admin physical selection accepts JSON-encoded `physical_room_ids` at legacy top level or within each indexed room. Public requests reject physical selection in both estimate and create, regardless of transport. Admin hotel scope is still enforced from `X-Booking-Business-ID`.

Do not mix a JSON array field and indexed fields for the same collection. Malformed JSON, conflicting duplicate indexed fields or sparse indexes return 400 without creating a booking. Booleans/numbers are validated by the same serializers as JSON. Existing idempotency, charges, guest handling and response shapes apply to all transports.

Nested room preference bracket fields are normalized using the OTA convention. Adding form-data support does not introduce pricing/persistence for extra beds, preferences, breakfast selection or coupons that are not part of the hourly serializers. These fields retain the existing JSON behavior. This change handles text form fields; guest identity files use the separate document-upload flow.

The Postman folder **Hourly multipart - OTA style form-data** includes estimate/create requests and complete saved response examples.

Room-charge descriptions use `1 x Hourly (3) x MMK 300000`, `2 x Day Stay x MMK 30000`, or `3 x Night Stay x MMK 45000`. The amount is the per-room unit price, with redundant trailing decimal zeroes removed. Dates/times are omitted from this display text and retained in structured stay fields/metadata. Existing hourly invoice lines are formatted this way when returned by the API; newly rendered PDF rows use the same description. Stored charges/totals are not rewritten.

The shared `GET /api/v1/public/bookings/{public_token}/` endpoint also includes `check_in_date`, `start_time`, and `end_time` when the booking source is hourly. These fields use the hotel timezone and the same actual session timestamps as the dedicated hourly detail endpoint. Other booking sources retain their existing response shape.

For hourly-source bookings, the shared public booking detail also returns `rate_type` (`day`, `night`, or `hourly`) and numeric `duration_hours` calculated from the actual session start/end; fractional durations are retained.

## OTA-style hourly booking and notification feeds

New admin UI list endpoints, scoped using `X-Booking-Admin-Key` and `X-Booking-Business-ID` (Core business ID):

```http
GET /api/v1/admin/hourly/booking-list/?limit=20&offset=1
GET /api/v1/admin/hourly/notification-list/?category=hourly&limit=20&offset=1
```

Run the Booking service migration **0098** before deploying this change:

```bash
python manage.py migrate --settings=config.settings.production
```

Migration 0098 adds `HourlyNotification.is_deleted` for OTA-style soft deletion. Existing notifications are retained and remain visible. No Core migration is required.

### Booking cards

The booking list returns `data.rooms` in the OTA record card style. One row is one allocated physical room in one hourly booking; a booking containing two Double rooms and one Deluxe produces three cards. `count` is the number of matching room cards, not unique bookings. Pagination is applied in the database, with `offset` a **1-based page number**, `limit` default 20 (maximum 100), and stable ordering by session start descending and reservation ID descending.

The response includes `count`, `returned_count`, `limit`, `offset`, `total_pages`, `has_next`, `has_previous`, `timezone`, `ordering`, and `rooms`. Room rows contain:

- `id` / `hourly_reservation_id`, physical/Core room IDs, room number, building/floor.
- OTA room card details: room type/name, beds/bed type, view, area/unit/area text and standard.
- Booking ID/code/reference/status, primary guest ID/name/phone and contact fields.
- `rate_type`, `duration_hours`, `start_at`, `end_at`, hotel-local `check_in_date`, `start_time`, `end_time`, and `stay_label`.
- Creation timestamp, hotel-local `created_date`, `created_time`, `created_days_ago` and `created_label`.
- `quantity: 1`, `room_type_quantity`, `booking_quantity`, `amount`, `unit_price`, `currency`, `booking_grand_total`, and the admin booking `detail_url`.

`amount`/`unit_price` are the frozen **per-physical-room base stay rate**. `booking_grand_total` is the complete booking amount including shared charges and is repeated on its cards; do not sum that field across cards. This feed is for room display, not revenue aggregation.

Default booking statuses match OTA records: `confirmed`, `checked_in`, `checked_out`. An explicit `status` can retrieve another valid status such as `pending_payment` or `canceled`. Additional filters:

```text
search=room number, room type name, booking code, contact or guest name/phone/email
rate_type=day|night|hourly
date=YYYY-MM-DD
date_from=YYYY-MM-DD
date_to=YYYY-MM-DD
```

Dates filter the **hotel-local session start date**. Group cards on the frontend by `check_in_date`; use `created_date` for the card's booking-created date. Date groups can span pages; pagination is over cards, not date groups. Existing `/admin/hourly/bookings/`, `/guests/`, `/room-board/` and booking-detail responses retain their shapes.

### Notification feed

The notification list returns the OTA-style `data.results` envelope with `count`, `returned_count`, `limit`, `offset`, `total_pages`, next/previous flags, `timezone`, `unread_count`, and `today_unread_count`. A notification is one persisted booking event, not one room card. Pending/unpaid checkout notifications remain available through the legacy notification endpoint; this UI feed shows notifications for confirmed, checked-in, checked-out, and canceled bookings.

Each result provides `id`, `hotel_id`, `business_id`, booking ID/code, `body`, `event`, `noti_type`, `read`, `noted`, `read_at`, `created`, `updated`, hotel-local creation date/time/label, and `is_deleted`. OTA navigation keys (`image`, `from_user`, `to_user`, `to_page`, `blog`) are also provided. `payload` is the JSON string for OTA compatibility; `payload_data` is the parsed object with guest contact, stay interval, kind/duration/date/time, quantity, all allocated room cards, and booking `detail_url`.

Filters: `category=hourly|bookings|updated|cancelled|payments`, `read=true|false`, `unread=true|false`, `search`, and date/range filters. `bookings` selects `new_booking`; `updated` selects payment/check-in/check-out events; `cancelled` selects cancellation. Notification date filters use the **event's hotel-local creation date**. Unread counts apply to the category/search/date scope before read/unread selection and before pagination; `today_unread_count` supplies the Today/New badge. Group results by `created_date`.

`noted` is an alias for the read state, matching the UI badge; it is not a separately saved staff note.

```http
POST /api/v1/admin/hourly/notifications/{id}/read/
Content-Type: application/json

{}
```

This marks read/noted. The equivalent `/noted/` endpoint also accepts `{}`. To restore unread state, send `{"read": false}` to either endpoint. Repeating the same action is safe. Both return the updated notification object.

```http
DELETE /api/v1/admin/hourly/notifications/{id}/
```

Deletes only the notification from visible feeds; the booking and notification audit row remain stored. `/admin/hourly/notification-list/{id}/` also supports POST read-state changes and DELETE. Deleted notifications cannot be marked read again. Existing legacy notification list/read-all/read-one operations remain supported and omit deleted rows.

The Postman folder **Hourly booking cards and notifications - OTA style** includes seven requests with full real test-fixture response examples for both feeds, room/guest search, new-only unread filtering, read/noted/unread, and deletion.

### Availability matched rates and nearest hourly durations

Dated availability returns only the searched kind in each room type's `rates`:
`day` search returns `day` data with `night: null` and `hourly: null`; `night`
search behaves equivalently. Hourly search returns a one-element `hourly` list,
with exactly one entry in that rate's `prices`; `day` and `night` are null.
The date-free configured room-type catalog continues to expose all configured rates.

For a requested 3 hours, availability considers configured durations of 3 hours
and longer. Each room type returns its shortest bookable duration, checking the
full actual interval plus cleaning time. Exact 3-hour hotels precede 4-hour,
5-hour, then 6-hour hotels; price breaks duration ties. Shorter stays are excluded.
`selected_offer` and `booking_selection` contain the actual matched duration and
price, so forward `booking_selection` to estimate/create. The top-level `search`
retains the original requested duration. Core dated hourly directory ordering
uses the matching Booking Engine order before pagination. Deploy both services
for directory ordering; no database migration is required for this search change.

### Ordinary PMS cannot manage Hourly PMS rooms

Physical rooms with active Hourly selection are read-only in ordinary PMS.
PMS room search and automatic assignment exclude them. Direct assignment,
walk-in/reservation selection, physical-room edits and block create/edit/delete/
unblock return HTTP 400. PMS booking mutations also reject hourly bookings and
legacy PMS bookings with active assignments to hourly-selected rooms. Use the
hourly endpoints for Hourly PMS operations.

`GET /api/v1/admin/room-board/` excludes actively hourly-selected rooms from
room rows, floor rows and summary counts. Deselecting Hourly restores board visibility.
The physical-room detail endpoint additionally exposes `pms_actions_allowed`,
false for hourly rooms and true for ordinary rooms. Frontend should show an Hourly label and disable PMS
actions. Backend enforces the restriction independently. Deselecting a room from
Hourly restores ordinary PMS access. Existing physical room statuses are not
rewritten by this change. No migration required.

### Compact ordinary PMS room board

Both `data.rooms[]` and `data.floors[].rooms[]` return only:
`id`, `core_physical_room_id`, `building_id`, `floor_id`, `room_number`,
`building`, `is_hourly`, `timeline`, `timeline_text`, `next_reservations`,
`room_type`, `assignment`, `current_booking`, `operational_status`, `display_status`. The room-level `room_type` contains
only `id`, `core_room_type_id`, `name`. Existing nested assignment/current booking/
next reservation contents are retained. Use physical-room detail for the full
room response, including operational statuses, blocks and pricing details.

### Eligibility to enroll rooms into Hourly PMS

`GET /api/v1/admin/hourly/room-selection/?room_type_id=2292&is_selected=false`
retains the physical-room rows and adds:

```json
{
  "id": 81,
  "status": "vacant",
  "is_selected": false,
  "can_add_to_hourly": false,
  "selection_block_reason": "active_reservation"
}
```

An eligible vacant room returns `can_add_to_hourly: true` and
`selection_block_reason: null`. Disable selection when false. Reasons are
`inactive_room`, `room_type_not_selected`, `occupied`,
`cleaning`, `out_of_service`, `active_reservation`, `active_room_block`.
Already selected rooms return `is_selected: true`, `can_add_to_hourly: true`
and `selection_block_reason: null`, including occupied selected rooms. This flag
keeps existing checkboxes enabled; removal still enforces active Hourly booking
and cleaning-buffer safeguards. Omit `is_selected` to return both selected and
unselected rooms. Only unselected rooms undergo enrollment eligibility checks.
Active assigned PMS/overnight reservations include future confirmed bookings,
active payment holds and overdue checked-in stays. Released assignments,
cancelled/checked-out bookings and expired payment holds do not block enrollment.
Current or future active physical room blocks also prevent enrollment.

POST rooms and POST/PUT room-selection revalidate new selections inside the
existing transaction while physical rooms are locked. A conflicting room returns
HTTP 400 with `selected_room_ids` errors keyed by physical-room ID; a mixed batch
saves no changes. Re-selecting a room already enrolled in Hourly is idempotent.
GET does not hide ineligible rooms: callers can display them disabled with the
reason. Existing `is_selected` filtering is retained.

### Ordinary PMS: read-only Hourly Room tab

```http
GET /api/v1/admin/room-board/hourly-rooms/
X-Booking-Admin-Key: {{booking_admin_key}}
X-Booking-Business-ID: {{core_business_id}}
```

The response `data` contains `title: "Hourly Room"`, `hotel_id`,
`core_business_id`, `is_read_only: true`, `total_rooms`, and `rooms[]`.
Each room includes `id`, `core_physical_room_id`, `room_number`, building/floor
IDs and names, a compact `room_type` (id/Core ID/name), `is_hourly: true`,
`is_read_only: true`, and `pms_actions_allowed: false`.

This tab lists active physical rooms actively enrolled in Hourly, regardless of
current occupancy or online-sale closure, scoped to the business header.
Inactive/deselected rooms are excluded; an empty pool returns total 0 and [].
The ordinary PMS room board/building lists continue to exclude these rooms.
Display room-number tiles only and disable navigation/actions in this tab.
This endpoint supports GET/HEAD/OPTIONS only; mutation methods return 405.
Existing PMS mutation guards still apply to attempts through other PMS endpoints.
No schema migration or new Beat job is needed. A saved request/response example
is in the Postman collection folder `PMS - Read-only Hourly Room tab`.

### Hourly confirmation recipients

Confirmed hourly/day/night bookings notify both the guest and the hotel's
Merchant Verification contacts projected into `hotel.core_snapshot`:
`booking_notification_phone_number` for SMS and `booking_notification_email`
for email. Hotel messages use the same hourly Check-in + Stay content as guest
messages. Missing hotel contacts are skipped. Guest/hotel duplicate email
addresses (case-insensitive) and phone numbers (normalized Myanmar format) are
not sent twice. Visit77's OTA-only notification mailbox remains OTA-only.

Existing notification delivery tracking applies: sent deliveries are not resent,
failed sends are not automatically retried, and missed pending tasks are recovered
by the existing minute schedule. Historical skipped hotel deliveries are not
reset or resent automatically. No migration or new Beat schedule is required;
restart the Booking API and Celery workers after deployment.

### Current-minute hourly search (Book now)

Hourly search and estimate accept a minute-precision start in the hotel's current
local minute. They move that start to at least five minutes after server time,
rounded up to a whole minute. For example, at `11:32:27`, requesting `11:32`
returns `start_at: 11:38:00` and (for one hour) `end_at: 12:38:00`. Availability,
rate-window boundaries and cleaning buffers are checked against the adjusted
interval. Older minutes remain invalid; scheduled future times are unchanged.
Day/night session behavior is unchanged.

Use search `booking_selection.start_at` in estimate. Display the estimate's
returned `check_in_date`, `start_time`, `end_time` and use its exact `start_at`
when creating the booking. All rooms in `rooms[]` share the adjusted session.
Create never silently moves a current/past start; it returns 400 and requires a
fresh search/estimate if the returned start has elapsed. Payment hold expires at
the earlier of the normal hold timeout or that selected start. The guest retains
the full requested hourly duration; the five-minute buffer is not deducted from
the stay. No migration or Core response format change is required.

### Confirmation-only notification feeds

Hourly notifications are now created once when the booking transitions to
`confirmed`, rather than when a pending booking is created. Payment, check-in,
check-out, cancellation and expiry do not create new hourly notifications.
Both `notification-list/` and legacy `notifications/` only show `new_booking`
events for confirmed/checked-in/checked-out bookings. Confirmation notifications
remain visible during the stay and after checkout. Canceled/expired/pending
bookings are excluded. Historical non-confirmation events are retained in the DB
but hidden; unread counts and mark-all-read follow the visible confirmation feed.
Legacy category values remain accepted, with non-confirmation categories empty.
No migration or historical notification backfill is performed.

### Confirmation date and stay layout

Hourly confirmation Check-in now shows only the hotel-local date (no time).
Email STAY shows the actual local start/end range on the first line, followed by
`Hourly (2hrs)` on a separate bold line. Day/night use the same layout with
`Day Stay` or `Night Stay`. SMS/plain-text email use, for example,
`Check-in: 31 Dec 2026` and `Stay: 1:30 PM – 3:30 PM / Hourly (2hrs)`.
Guest and merchant copies use the same layout. Ordinary overnight OTA/PMS
confirmation layout is unchanged.
