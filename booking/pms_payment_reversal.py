"""Audited correction of manually recorded PMS invoice payments (no refund call)."""
from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from booking.models import Booking, Invoice, Payment


@transaction.atomic
def reverse_invoice_payments(booking, invoice, reason, actor_core_user_id=None):
    # Use the same booking -> invoice -> payment lock order as PMS payment APIs.
    booking = Booking.objects.select_for_update().get(pk=booking.pk)
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk, booking=booking)
    if booking.source == Booking.Source.HOURLY or invoice.charge_scope != Invoice.ChargeScope.PMS:
        raise ValidationError({'invoice_id': 'Only ordinary PMS-scope invoices can be reversed.'})
    if booking.status not in {Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN}:
        raise ValidationError({'booking_id': 'Reverse payments only for an active confirmed or checked-in booking.'})
    if invoice.status == Invoice.Status.VOID or invoice.total <= 0:
        raise ValidationError({'invoice_id': 'Select a non-void invoice with a positive total.'})
    payments = list(Payment.objects.select_for_update().filter(invoice=invoice,
        status__in=[Payment.Status.PAID, Payment.Status.PARTIALLY_REFUNDED]).order_by('id'))
    if not payments:
        raise ValidationError({'invoice_id': 'This invoice has no active payments to reverse.'})
    manual = {Payment.Provider.CASH, Payment.Provider.MMQR, Payment.Provider.OTHER, Payment.Provider.DEMO}
    if invoice.coupon_discount_amount or any(p.provider not in manual or p.booking_id != booking.pk for p in payments):
        raise ValidationError({'invoice_id': 'Only manually recorded PMS payments can be reversed; gateway/coupon payments require their settlement flow.'})
    now = timezone.now().isoformat()
    amount = Decimal('0')
    for payment in payments:
        net = payment.amount - payment.refunded_amount
        amount += net
        payment.metadata = {**(payment.metadata or {}), 'pms_reversal': {
            'reason': reason, 'reversed_at': now, 'actor_core_user_id': actor_core_user_id,
            'previous_status': payment.status, 'reversed_amount': str(net),
            'original_amount': str(payment.amount), 'original_refunded_amount': str(payment.refunded_amount),
            'invoice_id': str(invoice.pk),
        }}
        payment.status = Payment.Status.REVERSED
        payment.save(update_fields=['status', 'metadata'])
    # Preserve payments on other PMS/OTA invoices, and never fabricate a refund.
    remaining_paid = sum((p.amount-p.refunded_amount for p in booking.payments.filter(
        status__in=[Payment.Status.PAID, Payment.Status.PARTIALLY_REFUNDED])), Decimal('0'))
    booking.amount_paid = remaining_paid
    booking.save(update_fields=['amount_paid', 'updated_at'])
    invoice.status = Invoice.Status.OPEN
    invoice.save(update_fields=['status', 'updated_at'])
    return payments, amount
