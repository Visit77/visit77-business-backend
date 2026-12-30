"""Unbilled in-house charges and a single payment-section projection."""
from decimal import Decimal, InvalidOperation
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from booking.models import Booking, Invoice, Payment, PMSStayCharge
from booking.pms_room_access import require_pms_booking

MONEY = dict(max_digits=14, decimal_places=2)


class ChargeLineInput(serializers.Serializer):
    description = serializers.CharField(max_length=255)
    quantity = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal('.01'), default=1)
    unit_price = serializers.DecimalField(**MONEY, min_value=0)


class ChargeTaxInput(serializers.Serializer):
    name = serializers.CharField(max_length=120)
    amount = serializers.DecimalField(**MONEY, min_value=0)


from booking.serializers import ManualInvoiceDiscountSerializer, ManualInvoiceAdjustmentSerializer


class StayChargeInput(serializers.Serializer):
    lines = ChargeLineInput(many=True, allow_empty=False, max_length=100)
    taxes = ChargeTaxInput(many=True, required=False, default=list, max_length=100)
    discount = ManualInvoiceDiscountSerializer(required=False, allow_null=True, default=None)
    adjustment = ManualInvoiceAdjustmentSerializer(required=False, allow_null=True, default=None)
    issue_invoice = serializers.BooleanField(required=False, default=False)
    note = serializers.CharField(required=False, allow_blank=True, default='')

    def to_internal_value(self, data):
        data = dict(data)
        # Preserve callers of the first charge API while returning the new rule format.
        if 'discount_total' in data:
            if 'discount' in data:
                raise ValidationError({'discount':'Use discount or legacy discount_total, not both.'})
            try:
                amount = Decimal(str(data.pop('discount_total')))
            except (InvalidOperation, ValueError, TypeError):
                raise ValidationError({'discount':'Use a valid discount rule.'})
            data['discount'] = {'mode':'fixed','value':amount} if amount else None
        if 'adjustment' in data and data['adjustment'] is not None and not isinstance(data['adjustment'], dict):
            try:
                amount = Decimal(str(data['adjustment']))
                if not amount.is_finite():
                    raise ValueError
            except (InvalidOperation, ValueError, TypeError):
                raise ValidationError({'adjustment':'Use operation, mode and value.'})
            data['adjustment'] = {'operation':'subtract' if amount<0 else 'add','mode':'fixed','value':abs(amount)} if amount else None
        return super().to_internal_value(data)


def require_in_house(booking):
    require_pms_booking(booking)
    if booking.status != Booking.Status.CHECKED_IN:
        raise ValidationError({'booking_id':'Stay charges require a checked-in booking.'})


def charge_values(data, instance=None):
    def get(key, default):
        return data.get(key,getattr(instance,key,default))
    lines = get('lines',[])
    taxes = get('taxes',[])
    subtotal = sum((Decimal(str(x['quantity']))*Decimal(str(x['unit_price'])) for x in lines),Decimal(0)).quantize(Decimal('.01'))
    tax_total = sum((Decimal(str(x['amount'])) for x in taxes),Decimal(0))
    from booking.services import _manual_invoice_amount
    discount_rule = data.get('discount', getattr(instance,'discount_rule',None))
    adjustment_rule = data.get('adjustment', getattr(instance,'adjustment_rule',None))
    discount = _manual_invoice_amount(discount_rule, subtotal)
    adjustment = _manual_invoice_amount(adjustment_rule, subtotal)
    if adjustment_rule and adjustment_rule['operation'] == 'subtract':
        adjustment = -adjustment
    if subtotal - discount + adjustment < 0:
        raise ValidationError({'discount':'Discount/adjustment cannot exceed the charge subtotal.'})
    total = subtotal-discount+adjustment+tax_total
    if total < 0 or max(subtotal, tax_total, total) > Decimal('999999999999.99'):
        raise ValidationError({'total':'Charge totals must be nonnegative and fit within 12 integer digits.'})
    # Match the established invoice rounding rule before displaying a saved charge.
    from booking.money_display import round_mmk
    currency = instance.booking.currency if instance else data['_currency']
    total = round_mmk(total,currency)
    return dict(lines=[{'description':x['description'],'quantity':str(x['quantity']),'unit_price':str(x['unit_price'])} for x in lines],
        taxes=[{'name':x['name'],'amount':str(x['amount'])} for x in taxes],
        discount_rule=_rule_json(discount_rule), adjustment_rule=_rule_json(adjustment_rule),
        subtotal=subtotal,tax_total=tax_total,discount_total=discount,adjustment=adjustment,total=total,note=get('note',''))


def _rule_json(rule):
    if rule is None:
        return None
    return {key: str(value) if isinstance(value,Decimal) else value for key,value in rule.items()}


def _response_rule(rule):
    return dict(rule,value=Decimal(str(rule['value']))) if rule else None


def charge_data(charge):
    return {'id':str(charge.pk),'number':charge.number,'title':f'Charge ({charge.number})',
        'status':charge.status,'currency':charge.booking.currency,'lines':charge.lines,'taxes':charge.taxes,
        **{key:getattr(charge,key) for key in ('subtotal','discount_total','tax_total','total','note')},
        'discount':_response_rule(charge.discount_rule), 'adjustment':_response_rule(charge.adjustment_rule),
        'adjustment_amount':charge.adjustment,
        'invoice_id':str(charge.invoice_id) if charge.invoice_id else None,
        'can_edit':charge.status=='unbilled' and charge.booking.status=='checked_in',
        'can_delete':charge.status=='unbilled' and charge.booking.status=='checked_in',
        'created_at':charge.created_at,'updated_at':charge.updated_at}


def issue_invoice(charge):
    return issue_combined_invoice([charge])


def issue_combined_invoice(charges):
    charges = list(charges)
    if not charges:
        raise ValidationError({'charge_ids': 'Select at least one charge.'})
    booking = charges[0].booking
    require_in_house(booking)
    if any(c.booking_id != booking.pk for c in charges):
        raise ValidationError({'charge_ids': 'Charges must belong to the same booking.'})
    existing = {c.invoice_id for c in charges if c.invoice_id}
    if existing:
        if len(existing) != 1 or any(c.invoice_id is None for c in charges):
            raise ValidationError({'charge_ids': 'Already issued invoices cannot be merged. Select only unbilled charges.'})
        invoice = charges[0].invoice
        if invoice.status == Invoice.Status.VOID:
            raise ValidationError({'charge_ids': 'This charge invoice was voided.'})
        return invoice
    if any(c.status != 'unbilled' for c in charges):
        raise ValidationError({'charge_ids': 'Only unbilled charges can be invoiced.'})
    from booking.services import create_invoice
    booking.refresh_from_db()
    lines, taxes, snapshots = [], [], []
    for charge in charges:
        lines.extend(dict(x, metadata={'line_type': 'manual_charge', 'stay_charge_id': str(charge.pk),
            'charge_number': charge.number}) for x in charge.lines)
        if charge.adjustment:
            lines.append({'description': (charge.adjustment_rule or {}).get('description') or 'Adjustment',
                'quantity': 1, 'unit_price': charge.adjustment,
                'metadata': {'line_type': 'adjustment', 'stay_charge_id': str(charge.pk)}})
        taxes.extend({'title': x['name'], 'amount': x['amount'], 'mode': 'fixed', 'value': x['amount']} for x in charge.taxes)
        snapshots.append({'charge_id': str(charge.pk), 'number': charge.number,
            'input': {'discount': charge.discount_rule, 'adjustment': charge.adjustment_rule},
            'calculation_base': str(charge.subtotal), 'discount_amount': str(charge.discount_total),
            'adjustment_amount': str(charge.adjustment)})
    snapshot = {'taxes': taxes, 'service_charges': [], 'stay_charges': snapshots,
        'manual_adjustments': snapshots[0] if len(charges) == 1 else {'charges': snapshots}}
    invoice = create_invoice(booking, Invoice.Type.EXTRA_SERVICE, lines,
        tax_total=sum(c.tax_total for c in charges), discount_total=sum(c.discount_total for c in charges),
        note='\n'.join(c.note for c in charges if c.note), add_to_booking_total=True,
        charge_scope=Invoice.ChargeScope.PMS, charge_snapshot=snapshot, allow_signed_adjustments=True)
    if invoice.total != sum(c.total for c in charges):
        raise ValidationError({'total': 'Charge and invoice totals differ. Review the saved charges.'})
    if invoice.total == 0:
        invoice.status = Invoice.Status.PAID
        invoice.save(update_fields=['status', 'updated_at'])
    for charge in charges:
        charge.invoice = invoice
        charge.status = 'invoiced'
        charge.save(update_fields=['invoice', 'status', 'updated_at'])
    return invoice


def require_no_unbilled_charges(booking):
    rows=list(booking.stay_charges.filter(status='unbilled').values('id','number','total'))
    if rows:
        raise ValidationError({'charges':'Issue and settle or cancel all unbilled charges before checkout.',
                               'unbilled_charges':rows})


def payment_section(booking, request=None):
    from booking.serializers import InvoiceSerializer, PaymentSerializer
    items=[]
    invoice_balance=Decimal(0)
    invoices=booking.invoices.exclude(status=Invoice.Status.VOID).select_related('booking__hotel').prefetch_related('receipts','lines','stay_charges').order_by('issued_at','id')
    for invoice in invoices:
        paid, balance=invoice.paid_amount,invoice.balance
        invoice_balance+=balance
        receipts=[p for p in invoice.receipts.all() if p.receipt_number and p.status in (Payment.Status.PAID,Payment.Status.PARTIALLY_REFUNDED)]
        receipts.sort(key=lambda p:(p.paid_at or p.created_at,p.created_at,str(p.pk)))
        receipt_rows=[{'id':str(p.pk),'receipt_number':p.receipt_number,'amount_paid':p.amount,
            'refunded_amount':p.refunded_amount,'net_amount_paid':p.amount-p.refunded_amount,
            'paid_at':p.paid_at,'pdf_url':PaymentSerializer(p,context={'request':request}).data['receipt_pdf_url']} for p in receipts]
        latest=receipt_rows[-1] if receipt_rows else None
        complete=balance==0
        is_receipt=complete and latest is not None
        charges = list(invoice.stay_charges.all())
        charge = charges[0] if len(charges) == 1 else None
        selectable = balance > 0 and booking.status == 'checked_in'
        items.append({'type':'receipt' if is_receipt else 'invoice',
            'id':str(invoice.pk),'title':latest['receipt_number'] if is_receipt else invoice.invoice_number,
            'status':'paid' if complete else 'partially_paid' if paid>0 else 'unpaid',
            'charge_ids': [str(c.pk) for c in charges],
            'charge_titles': [f'Charge ({c.number})' for c in charges],
            'charge_id': str(charge.pk) if charge else None,
            'charge_title': f'Charge ({charge.number})' if charge else None,
            'is_selectable': selectable, 'selection_type': 'invoice' if selectable else None,
            'selection_id': str(invoice.pk) if selectable else None,
            'invoice_id':str(invoice.pk),'receipt_id':latest['id'] if is_receipt else None,
            'receipt_amount_paid':latest['amount_paid'] if is_receipt else None,
            'amount':invoice.total,'amount_paid':paid,'balance':balance,
            'balance_label':'Remaining Balance' if paid>0 else 'Amount Due',
            'can_make_payment':balance>0 and booking.status=='checked_in',
            'pdf_url':latest['pdf_url'] if is_receipt else InvoiceSerializer(invoice,context={'request':request}).get_invoice_pdf_url(invoice),
            'receipts':receipt_rows})
    unbilled=list(booking.stay_charges.filter(status='unbilled').order_by('number'))
    unbilled_total=sum((charge.total for charge in unbilled),Decimal(0))
    for charge in unbilled:
        items.append({'is_selectable': booking.status == 'checked_in',
            'selection_type': 'charge' if booking.status == 'checked_in' else None,
            'selection_id': str(charge.pk) if booking.status == 'checked_in' else None,
            'type':'charge','id':str(charge.pk),'title':f'Charge ({charge.number})','status':'unbilled',
            'charge_id':str(charge.pk),'invoice_id':None,'receipt_id':None,
            'amount':charge.total,'amount_paid':Decimal(0),'balance':charge.total,'balance_label':'Amount Due',
            'can_make_payment':booking.status=='checked_in','pdf_url':None,'receipts':[]})
    total=invoice_balance+unbilled_total
    return {'selectable_count': sum(item['is_selectable'] for item in items),
        'selectable_balance': sum((item['balance'] for item in items if item['is_selectable']), Decimal(0)),
        'can_settle_selected': any(item['is_selectable'] for item in items),
        'currency':booking.currency,'unbilled_total':unbilled_total,'invoice_balance_total':invoice_balance,
        'outstanding_balance':total,'can_check_out':booking.status=='checked_in' and not unbilled and invoice_balance==0,
        'can_make_payment_for_all':booking.status=='checked_in' and (total>0 or bool(unbilled)),'items':items}
