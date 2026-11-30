# Hotel OTA operational status

```http
PATCH /api/v1/admin/bookings/{booking_id}/hotel-ota-status/
X-Booking-Admin-Key: <key>
X-Booking-Business-ID: <core_business_id>
Content-Type: application/json

{
  "status": "no_show",
  "release_inventory": false,
  "note": "Guest did not arrive; retain the room allocation."
}
```

`POST` is also supported. Only OTA bookings belonging to the scoped hotel are
accepted; confirmed, checked-in and checked-out bookings can be annotated. PMS
bookings cannot use this action. Status choices are `no_show`, `cancel`, `refund`.

- No-show defaults `release_inventory` to true. Send false to keep inventory.
- Cancel and refund always release inventory, even if false is sent.
- Released inventory cannot be retained/restored by a later status update.
- Release is performed once: active assignments are released and daily counters
  are reconciled without releasing another booking's allocation.
- This action never changes Booking.status, is_no_show, payments, refund amounts,
  coupons or settlement totals. Refund here is an annotation, not a money refund.
- These are separate from the existing `/no-show/`, `/cancel/` and `/refund/`
  lifecycle/payment actions. Use `/hotel-ota-status/` for this hotel UI.

The response is the booking payload, including `hotel_ota_status`,
`hotel_ota_status_label`, `hotel_ota_note`, `hotel_ota_inventory_released` and
`hotel_ota_status_updated_at`. OTA records, PMS booking detail/room-board records
and superadmin booking records expose this annotation. Remittance collection and
ledger items include the annotation plus `note`; `note` and the PDF Note column
show only the status label (No Show, Cancel, Refund), without the custom note.

`GET` the same endpoint for current status and the chronological action history
(newest first), including actor ID when authentication supplies one. Changes are
serialized per booking and saved transactionally with inventory and history.

Deploy migration `0092_booking_hotel_ota_inventory_released_and_more`, then restart
web and workers. No payment refund is initiated by this endpoint.
