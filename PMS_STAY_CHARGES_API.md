# PMS in-house charges and payment section

Use this for checked-in ordinary PMS stays, including OTA-origin guests managed
in PMS. Hourly bookings/rooms remain excluded by the PMS access guards.

Import `postman/Visit77-PMS-Stay-Charges.postman_collection.json`. It contains
38 requests with actual response examples generated against an isolated test DB.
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

## Continue Payment directly from the charge form

Use the existing create endpoint with `issue_invoice: true`:

```http
POST /api/v1/admin/bookings/{{booking_id}}/charges/
Idempotency-Key: {{continue_save_key}}
```

```json
{
  "lines": [{"description": "Beer Can", "quantity": 1, "unit_price": 5000}],
  "discount": {"mode": "fixed", "value": 2000},
  "adjustment": {"operation": "subtract", "mode": "fixed", "value": 500},
  "issue_invoice": true
}
```

The response keeps the charge fields (`id`, `status: "invoiced"`, `invoice_id`,
`can_edit: false`, `can_delete: false`) and adds `invoice` containing the full
issued InvoiceSerializer response, its number, total (2,500 in this example),
balance, charge groups and PDF URL. Open the invoice/payment screen using that
object. Payment is not recorded by this call; use the existing payment endpoint
after the guest confirms. No separate issue-invoice request is needed.

For **Save Charge**, omit `issue_invoice` or send false; the response/behavior
remains unbilled with no invoice. For a previously saved unbilled charge, PATCH
`/charges/{{charge_id}}/` with `{"issue_invoice": true}` and any edited form fields.
It updates the charge and issues the invoice atomically. An issue failure rolls
back both the charge save and invoice creation.

Send a unique Idempotency-Key for each save/continue action and retain it on
retries. Replaying the same create or PATCH request returns the original issued
invoice, even though an issued charge is now immutable. A different request with
the same key is rejected. The header remains optional for existing clients;
without it a repeated POST represents another new charge.

Postman includes the alternative folder **Continue Payment - Save Charge and
issue Invoice atomically**, with create-and-issue, payment, save-only and
PATCH-and-issue examples. Use a currently checked-in booking for that folder.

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
Combined invoice cards expose `charge_ids` and `charge_titles` arrays; the legacy
singular `charge_id`/`charge_title` is populated only for a single charge.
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

## Select individual charges to issue or pay

Checkbox state is kept by the frontend. Each payment-section item includes
`is_selectable`, `selection_type` (`charge` or `invoice`) and `selection_id`.
Paid receipt cards are not selectable. Invoice cards also include their associated
`charge_id` and `charge_title` when created from a charge. Sum selected `balance`
values, using only the remaining balance for partially paid invoices.
The section includes `selectable_count`, `selectable_balance` and
`can_settle_selected`. Select All collects all selectable IDs.

Issue only checked unbilled charges before showing the payment screen:

```http
POST /api/v1/admin/bookings/{{booking_id}}/charges/issue-invoices/
```

```json
{"charge_ids": ["{{selected_charge_1_id}}", "{{selected_charge_3_id}}"]}
```

Returns `invoices[]`, `selected_total` (remaining balances), and refreshed
`payment_section`. No payment is recorded. Repeating the same selection reuses
the existing combined invoice. Returns singular `invoice` as well as a one-element
`invoices[]` for compatibility. All selected unbilled charges share that invoice;
line metadata and the snapshot preserve each charge and its discount/adjustment/tax rules.

Pay only the checked items:

```http
POST /api/v1/admin/bookings/{{booking_id}}/settle-selected/
Idempotency-Key: {{settle_remaining_selected_key}}
```

```json
{
  "charge_ids": ["{{selected_charge_2_id}}"],
  "invoice_ids": ["{{selected_invoice_3_id}}"],
  "provider": "cash",
  "amount": 8500
}
```

Provide `charge_ids`, `invoice_ids`, or both (at least one ID, up to 100 per list).
Unbilled selected charges are issued and paid together; already issued charges
can also be selected by charge ID. Do not select the same invoice through both
lists. Provider is `cash`, `mmqr`, or `other`; `provider_reference` is optional.
These endpoints record accepted payments; they do not debit a payment gateway.

The amount must equal the current sum of selected balances. For charges of
2500, 5000 and 3500, selecting only the first pays 2500 and leaves 8500 outstanding.
Unselected charges remain unissued and unselected invoices remain unpaid.
Returns `invoices[]`, `payments[]`, `selected_total` and refreshed `payment_section`.
All selected unbilled charges are combined into one new invoice and one full-payment
receipt. Existing issued invoices retain their identities and are paid separately;
they cannot be merged or reissued. Select a combined invoice by its invoice ID.
Selecting any already issued charge pays the entire linked invoice remaining balance,
including other charges on that invoice. Prefer `invoice_ids` from the UI card.

Selection must belong to this checked-in PMS booking. Cancelled charges, paid or
void invoices, duplicate selections and stale amounts are rejected. Issuing and
paying are atomic: any failure rolls back the entire selection. The payment key
is required; reuse the same key for a retry of the same request, and a new key for
a new selection. A replay returns the original response without duplicate payments.
Refresh physical room detail or stay bill after each action. Apply migration `0105_grouped_stay_charge_invoices` before serving this change;
it changes the charge-to-invoice link to many-to-one and preserves existing links.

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
combines all unbilled charges into one new invoice, and applies each remaining
invoice balance as a payment/receipt. Existing issued invoices remain separate. Returns `payments[]` and refreshed `payment_section`.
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
`0102_pmsstaycharge_adjustment_rule_and_more` and
`0105_grouped_stay_charge_invoices`,
before serving this version. Restart the Booking API and existing worker services
with the release. No new Beat schedule is needed. Historical invoices/receipts are
read into the payment section; historical unbilled charges are not invented.

## PMS pending-charge totals after a partial payment

PMS invoice `pending_charge_groups` now exposes:

```json
{
  "total_additional_charges": 76000,
  "previous_balance": 100000,
  "grand_total": 176000
}
```

`total_additional_charges` retains the former pending `grand_total` calculation,
including the pending section's discount, adjustment, service charges and taxes.
`grand_total` is now that total plus the latest receipt's remaining balance.
Existing removed-charge `credits` stay separate; `payment_summary.amount_due`
remains the authoritative payable balance. `payment_summary.pending_charges_total`
continues to contain only additional charges, preventing double counting.

New receipt snapshots freeze this pending section before the payment. After the
payment, the invoice's pending section carries only the new remaining balance
until more charges are added. Receipt detail adapts historical PMS pending totals
for display without rewriting saved receipt snapshots or monetary records.
OTA and Hourly pending totals retain their existing behavior. No migration is required.

## Reverse PMS invoice payments to Unpaid

```http
POST /api/v1/admin/bookings/{{booking_id}}/invoices/{{reversal_invoice_id}}/reverse-payments/
X-Booking-Admin-Key: {{booking_admin_key}}
X-Booking-Business-ID: {{core_business_id}}
Idempotency-Key: {{invoice_reversal_key}}
```

```json
{"reason": "Payment entered incorrectly; correcting invoice total"}
```

Reason (nonblank, up to 1000 characters) and Idempotency-Key are required.
Optional `X-Core-User-ID` is saved with the reversal audit. This corrects **all
active paid/partially-refunded payments on this invoice**, not every invoice in
the booking; no amount field is needed. The invoice must be PMS-scope on an
active confirmed/checked-in ordinary PMS booking. OTA-scope and Hourly invoices,
void/zero invoices, and already-unpaid invoices are rejected. An OTA-origin guest
can reverse a separate PMS-scope manual-service invoice; the OTA invoice remains
untouched. Only manually recorded cash/MMQR/other/demo payments are supported;
gateway/coupon payments and coupon-funded invoices use their own settlement flow.

Response includes `payment_status: unpaid`, `reversed_amount`, `booking_amount_paid`,
`invoice`, `reversed_payments[]` and refreshed `payment_section`. Invoice status
is `open`, its paid amount is zero and its balance equals its unchanged total.
Correcting the invoice total is a separate request after reversal. All changes
are atomic and business/booking-scoped. Reuse the same key for retries; the same
key replays its original result and never reverses newly recorded payments.
Use a new key for a new correction, and refresh room detail/stay bill afterwards.

Payments become `status: reversed`; original amount, refunded_amount, receipt
number, timestamp, frozen snapshot and PDF remain unchanged. `metadata.pms_reversal`
records the reason, actor, time, previous status and net amount reversed. Existing
refund amounts are preserved rather than counted twice. Booking amount paid is
recomputed from remaining active payments across all its invoices. Payment history
and original receipt detail remain readable; receipt detail exposes `is_reversed`,
`payment_status` and `reversal`. Reversed receipts are excluded from latest receipt
and active payment cards. Original receipt PDFs are retained audit documents,
not evidence of a still-active payment after reversal. No gateway refund, SMS or
email is sent by this operation. Repayment creates a new payment and receipt.

Apply migration `0106_payment_reversed_status` and restart Booking API/workers.
The Postman folder **PMS Invoice - Reverse payments to Unpaid** contains five
actual isolated request/response examples, including original receipt history.
