# PMS in-house charges and payment section

Use this for checked-in ordinary PMS stays, including OTA-origin guests managed
in PMS. Hourly bookings/rooms remain excluded by the PMS access guards.

Import `postman/Visit77-PMS-Stay-Charges.postman_collection.json`. It contains
19 requests with actual response examples generated against an isolated test DB.
Set `booking_base_url`, `booking_admin_key`, `core_business_id`, `booking_id`, and
`physical_room_id`. The booking and physical room must belong to the same
business and the booking must be checked in. Requests capture charge/invoice IDs.
Use fresh payment keys for new actions; retain the same key when retrying one
payment. The collection's example amounts follow its sample charge flow.

All endpoints require `X-Booking-Admin-Key` and `X-Booking-Business-ID`.
Bodies use `Content-Type: application/json`. Responses use the normal
`count/message/status_code/data/error` envelope.

## Save, edit and cancel a charge without an invoice

```http
POST /api/v1/admin/bookings/{{booking_id}}/charges/
```

```json
{
  "lines": [{"description": "Beer Can", "quantity": 2, "unit_price": 2500}],
  "discount": {"mode": "fixed", "value": 500},
  "adjustment": {"operation": "subtract", "mode": "fixed", "value": 200},
  "taxes": [{"name": "Service Tax", "amount": 100}],
  "note": "Beer service"
}
```

The total is 4,400 MMK. Quantity defaults to 1. Discount uses `mode` and `value`;
adjustment uses `operation`, `mode`, `value` and optional `description`.
Modes are `fixed` and `percentage`; operations are `add` and `subtract`.
Both percentages use the charge line subtotal before discount, adjustment and
taxes, matching booking invoice adjustments. For example, subtotal 5,000 with
10% discount and a 4% subtract adjustment gives 500 discount and -200 adjustment.
Values must be positive; percentages cannot exceed 100. Send null to clear a rule,
and omit a rule on PATCH to retain it. Tax amounts must be nonnegative.
The discounted/adjusted subtotal and final total cannot be negative.

Charge responses return `discount` and `adjustment` rule objects, plus calculated
`discount_total` and signed `adjustment_amount`. Issued invoice `charge_groups`
retains the same rules and computed amounts. Legacy `discount_total` and numeric
adjustment inputs remain supported as fixed rules; prefer the rule objects.
Older saved charges are migrated to equivalent fixed rules without changing totals.
Money follows existing MMK invoice rounding. Tax amounts are explicit; this flow
does not add hotel-configured PMS fees/taxes a second time. Save Charge creates
no invoice, invoice number, payment or receipt, and does not change the issued
room invoice. Charges use stable per-booking numbers, including after cancellation.

```http
GET    /api/v1/admin/bookings/{{booking_id}}/charges/
GET    /api/v1/admin/bookings/{{booking_id}}/charges/{{charge_id}}/
PATCH  /api/v1/admin/bookings/{{booking_id}}/charges/{{charge_id}}/
DELETE /api/v1/admin/bookings/{{booking_id}}/charges/{{charge_id}}/
```

PATCH accepts the same fields; lists replace their prior contents. DELETE marks
an unbilled charge cancelled, preserving its audit row/number. Only unbilled
charges may be edited/cancelled, and only while checked in. Cancelled charges
are absent from the active list/payment section.

## Make Payment: issue the saved charge invoice

```http
POST /api/v1/admin/bookings/{{booking_id}}/charges/{{charge_id}}/issue-invoice/
```

Body `{}`. Returns `charge_id`, `status: "invoiced"`, and the complete `invoice`
object, including its ID, number, lines, totals, balance and PDF URL. Repeating
this request returns the same invoice and never adds the charge to booking totals
twice. The original paid room invoice stays separate. The saved charge becomes
read-only. A voided issued invoice is not silently reissued.

The service invoice/receipt PDF uses **Charge Description**, negative discounts,
and signed adjustments. Unpaid uses **Amount Due**; a payment uses **Remaining
Balance**. An unpaid invoice does not create a receipt. Zero-total charges can be
issued and resolved without fabricating a payment or receipt.

## Pay one invoice

```http
POST /api/v1/admin/bookings/{{booking_id}}/payment/
Idempotency-Key: {{partial_payment_key}}
```

```json
{
  "invoice_id": "{{invoice_id}}",
  "payment_type": "deposit",
  "provider": "cash",
  "status": "paid",
  "amount": 2000
}
```

For the remaining 2,400 send `payment_type: "balance"` and `amount: 2400`, with a
new key. Full/balance payments must match the invoice balance. The existing
payment endpoint remains compatible without the header, but the frontend should
always send a unique key for each payment and reuse it for retries. Reusing a key
with a different request returns 400. Replaying an accepted payment returns its
original result even after its invoice is paid. Cash/manual payments use the
existing payment recording flow; these APIs do not initiate a gateway debit.

Choosing Unpaid means stopping after issue-invoice and making no payment request.

## Physical room detail payment cards

```http
GET /api/v1/admin/physical-rooms/{{physical_room_id}}/?date=2026-12-30
```

Existing full room detail and `current_booking.invoices` remain. When a current
ordinary PMS booking exists, `current_booking.payment_section` contains:

```json
{
  "currency": "MMK",
  "unbilled_total": 2500,
  "invoice_balance_total": 2400,
  "outstanding_balance": 4900,
  "can_check_out": false,
  "can_make_payment_for_all": true,
  "items": []
}
```

Render `items` directly. One card represents one invoice or unbilled charge:

* `type: "charge"`: stable `Charge (1)` title, unbilled, no invoice/receipt/PDF.
* `type: "invoice"`: unpaid or partially paid invoice, outstanding balance,
  invoice PDF, and `receipts[]` containing any already accepted payments.
* `type: "receipt"`: fully paid invoice with receipts; the title, `receipt_id`
  and `pdf_url` identify its latest receipt. `receipts[]` retains every payment.

Invoice cards expose `amount` (invoice total), `amount_paid` (aggregate net paid),
`balance`, `balance_label`, `can_make_payment`, `invoice_id`, `receipt_id`,
`pdf_url` and `receipts`. `receipt_amount_paid` is the latest receipt's individual
payment amount on a receipt card. Each receipt row has `amount_paid`,
`refunded_amount`, `net_amount_paid`, `paid_at`, number and PDF URL. Never label
aggregate invoice payments as a single receipt's actual payment amount.

Charge cards expose the same core amount/balance fields and `charge_id`.
An invoiced charge is no longer returned as an unbilled card; a fully paid invoice
is represented by a receipt card, not a second invoice card. Thus outstanding
balances are counted once. Void invoices/cancelled charges are excluded. A paid
zero-total invoice with no payment stays an invoice card, without a fake receipt.
No active booking means `current_booking: null`, as before.

```http
GET /api/v1/admin/bookings/{{booking_id}}/stay-bill/
```

This retains `invoices` and adds `unbilled_charges`, `payment_section`,
`unbilled_total`, `invoice_balance_total`, `outstanding_balance`, `can_check_out`.
Refresh this response after every save/issue/payment/cancellation.

## Make Payment for All

```http
POST /api/v1/admin/bookings/{{booking_id}}/settle-all/
Idempotency-Key: {{settle_all_key}}
```

```json
{"provider": "cash", "amount": 4900}
```

Provider is `cash`, `mmqr`, or `other`; amount must exactly match current
`outstanding_balance`. The key is required. The transaction locks the booking,
issues its unbilled invoices, and applies each remaining invoice balance as a
separate payment/receipt. Returns `payments[]` and refreshed `payment_section`.
Old partially paid invoices are settled without recreating them. A stale amount
or any failure rolls back the entire DB operation. Reusing the same key/request
returns the original result and does not duplicate invoices or payments.

## Checkout

Both booking checkout and single-room checkout reject unbilled charges, even
zero-total ones, and reject any outstanding non-void invoice. Resolve an unbilled
charge by invoicing it or cancelling it. Only a checked-in booking with no
unbilled charges and zero invoice balances has `can_check_out: true`.
Adding a new charge after paying reopens the checkout restriction. Requests
mutating charges, issuing invoices, paying and checking out lock the same booking.

## Deploy

Run the Booking Engine migrations, including `0101_pmspaymentoperation_pmsstaycharge` and
`0102_pmsstaycharge_adjustment_rule_and_more`,
before serving this version. Restart the Booking API and existing worker services
with the release. No new Beat schedule is needed. Historical invoices/receipts are
read into the payment section; historical unbilled charges are not invented.
