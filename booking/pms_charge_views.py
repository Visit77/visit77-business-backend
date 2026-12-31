import hashlib
import json
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.views import APIView
from booking.models import Booking, Invoice, PMSStayCharge, PMSPaymentOperation, Payment
from booking.permissions import HasBookingAdminKey
from config.response_formatter import success
from booking.pms_room_access import require_pms_booking
from booking.pms_charges import StayChargeInput, charge_values, charge_data, issue_invoice, issue_combined_invoice, payment_section, require_in_house


def scoped_booking(request, booking_id):
    booking=get_object_or_404(Booking.objects.select_for_update().select_related('hotel'),
        pk=booking_id,hotel__core_business_id=getattr(request,'booking_core_business_id',None))
    require_pms_booking(booking)
    return booking


def idempotent_operation(booking, key, payload, operation):
    if not key or len(key)>128:
        raise ValidationError({'Idempotency-Key':'Supply a unique Idempotency-Key header (maximum 128 characters).'})
    fingerprint=hashlib.sha256(json.dumps(payload,sort_keys=True,cls=DjangoJSONEncoder).encode()).hexdigest()
    previous=PMSPaymentOperation.objects.filter(booking=booking,key=key).first()
    if previous:
        if previous.fingerprint!=fingerprint:
            raise ValidationError({'Idempotency-Key':'This key was already used with a different request.'})
        return previous.result
    result=operation()
    stored=json.loads(json.dumps(result,cls=DjangoJSONEncoder))
    PMSPaymentOperation.objects.create(booking=booking,key=key,fingerprint=fingerprint,result=stored)
    return stored


class PMSStayChargesView(APIView):
    permission_classes=[HasBookingAdminKey]
    business_scoped=True

    @transaction.atomic
    def get(self,request,booking_id,charge_id=None):
        booking=scoped_booking(request,booking_id)
        if charge_id:
            return success(charge_data(get_object_or_404(PMSStayCharge,booking=booking,pk=charge_id)))
        return success([charge_data(charge) for charge in booking.stay_charges.exclude(status='cancelled').select_related('booking')])

    @staticmethod
    def saved_response(charge, request, issue=False):
        if issue:
            invoice = issue_invoice(charge)
        result = charge_data(charge)
        if issue:
            from booking.serializers import InvoiceSerializer
            result['invoice'] = InvoiceSerializer(invoice, context={'request':request}).data
        return result

    @transaction.atomic
    def post(self,request,booking_id,charge_id=None):
        if charge_id:
            from rest_framework.exceptions import MethodNotAllowed
            raise MethodNotAllowed(request.method)
        booking=scoped_booking(request,booking_id)
        serializer=StayChargeInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        def save():
            require_in_house(booking)
            data=charge_values(dict(serializer.validated_data,_currency=booking.currency))
            number=(booking.stay_charges.aggregate(n=Max('number'))['n'] or 0)+1
            charge=PMSStayCharge.objects.create(booking=booking,number=number,**data)
            return self.saved_response(charge,request,serializer.validated_data.get('issue_invoice',False))
        key=request.headers.get('Idempotency-Key')
        result=idempotent_operation(booking,key,dict(serializer.validated_data,operation='save_charge'),save) if key else save()
        return success(result,status=201,status_code=201)

    @transaction.atomic
    def patch(self,request,booking_id,charge_id=None):
        if charge_id is None:
            from rest_framework.exceptions import MethodNotAllowed
            raise MethodNotAllowed(request.method)
        booking=scoped_booking(request,booking_id)
        serializer=StayChargeInput(data=request.data,partial=True)
        serializer.is_valid(raise_exception=True)
        def save():
            require_in_house(booking)
            charge=get_object_or_404(PMSStayCharge,booking=booking,pk=charge_id,status='unbilled')
            charge.booking=booking
            for key,value in charge_values(serializer.validated_data,charge).items():setattr(charge,key,value)
            charge.save()
            return self.saved_response(charge,request,serializer.validated_data.get('issue_invoice',False))
        key=request.headers.get('Idempotency-Key')
        result=idempotent_operation(booking,key,dict(serializer.validated_data,operation='update_charge',charge_id=str(charge_id)),save) if key else save()
        return success(result)

    @transaction.atomic
    def delete(self,request,booking_id,charge_id=None):
        if charge_id is None:
            from rest_framework.exceptions import MethodNotAllowed
            raise MethodNotAllowed(request.method)
        booking=scoped_booking(request,booking_id)
        require_in_house(booking)
        charge=get_object_or_404(PMSStayCharge,booking=booking,pk=charge_id,status='unbilled')
        charge.status='cancelled';charge.save(update_fields=['status','updated_at'])
        return success({'id':str(charge.pk),'status':'cancelled'})


class PMSChargeIssueInvoiceView(APIView):
    permission_classes=[HasBookingAdminKey]
    business_scoped=True

    @transaction.atomic
    def post(self,request,booking_id,charge_id):
        booking=scoped_booking(request,booking_id)
        charge=get_object_or_404(PMSStayCharge,booking=booking,pk=charge_id)
        charge.booking=booking
        invoice=issue_invoice(charge)
        from booking.serializers import InvoiceSerializer
        return success({'charge_id':str(charge.pk),'status':charge.status,'can_edit':False,'can_delete':False,
            'invoice':InvoiceSerializer(invoice,context={'request':request}).data})


class PMSSettleAllView(APIView):
    permission_classes=[HasBookingAdminKey]
    business_scoped=True

    @transaction.atomic
    def post(self,request,booking_id):
        booking=scoped_booking(request,booking_id)
        class Input(serializers.Serializer):
            provider=serializers.ChoiceField(choices=['cash','mmqr','other'])
            amount=serializers.DecimalField(max_digits=14,decimal_places=2,min_value=0)
            provider_reference=serializers.CharField(required=False,allow_blank=True,default='')
        serializer=Input(data=request.data);serializer.is_valid(raise_exception=True)
        data=serializer.validated_data
        def settle():
            require_in_house(booking)
            section=payment_section(booking,request)
            if data['amount'] != section['outstanding_balance']:
                raise ValidationError({'amount':'Amount must equal the current outstanding balance. Refresh the stay bill.'})
            if not section['can_make_payment_for_all']:
                raise ValidationError({'amount':'No outstanding charges or invoices.'})
            charges = list(booking.stay_charges.filter(status='unbilled').order_by('number'))
            for charge in charges:
                charge.booking = booking
            if charges:
                issue_combined_invoice(charges)
            from booking.services import record_payment
            from booking.serializers import PaymentSerializer
            payments=[]
            for invoice in booking.invoices.exclude(status=Invoice.Status.VOID).prefetch_related('receipts').order_by('issued_at','id'):
                if invoice.balance>0:
                    payment=record_payment(booking,dict(data,invoice_id=invoice.pk,amount=invoice.balance,
                        payment_type=Payment.Type.BALANCE,status=Payment.Status.PAID),auto_assign=False)
                    payments.append(PaymentSerializer(payment,context={'request':request}).data)
            booking.refresh_from_db()
            return {'booking_id':str(booking.pk),'payments':payments,'payment_section':payment_section(booking,request)}
        return success(idempotent_operation(booking,request.headers.get('Idempotency-Key'),dict(data,operation='settle_all'),settle))


class PMSChargeSelectionInput(serializers.Serializer):
    charge_ids = serializers.ListField(child=serializers.UUIDField(), required=False, default=list, max_length=100)
    invoice_ids = serializers.ListField(child=serializers.UUIDField(), required=False, default=list, max_length=100)

    def validate(self, data):
        if not data['charge_ids'] and not data['invoice_ids']:
            raise ValidationError('Select at least one charge or invoice.')
        for key in ('charge_ids', 'invoice_ids'):
            if len(data[key]) != len(set(data[key])):
                raise ValidationError({key: 'Duplicate IDs are not allowed.'})
            data[key] = sorted(data[key], key=str)
        return data


def selected_payment_sources(booking, data):
    charges = list(booking.stay_charges.filter(pk__in=data['charge_ids']).select_related('invoice').order_by('number'))
    invoices = list(booking.invoices.filter(pk__in=data['invoice_ids']).prefetch_related('receipts').order_by('issued_at', 'id'))
    if len(charges) != len(data['charge_ids']) or len(invoices) != len(data['invoice_ids']):
        raise ValidationError({'selection': 'Every selected charge/invoice must belong to this booking.'})
    seen = {invoice.pk for invoice in invoices}
    total = 0
    for charge in charges:
        charge.booking = booking
        if charge.status == 'cancelled':
            raise ValidationError({'charge_ids': 'Cancelled charges cannot be selected.'})
        if charge.invoice_id:
            if charge.invoice_id in set(data['invoice_ids']):
                raise ValidationError({'selection': 'Select an issued charge by charge ID or invoice ID, not both.'})
            if charge.invoice_id not in seen:
                seen.add(charge.invoice_id)
                invoices.append(charge.invoice)
        else:
            if charge.status != 'unbilled':
                raise ValidationError({'charge_ids': 'Selected charge is not available for invoicing.'})
            total += charge.total
    for invoice in invoices:
        if invoice.status == Invoice.Status.VOID or invoice.balance <= 0:
            raise ValidationError({'invoice_ids': 'Select only unpaid or partially paid non-void invoices.'})
        total += invoice.balance
    return charges, invoices, total


class PMSSelectedIssueInvoicesView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    @transaction.atomic
    def post(self, request, booking_id):
        booking = scoped_booking(request, booking_id)
        require_in_house(booking)
        class Input(serializers.Serializer):
            charge_ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False, max_length=100)
            def validate_charge_ids(self, ids):
                if len(ids) != len(set(ids)):
                    raise ValidationError('Duplicate IDs are not allowed.')
                return ids
        serializer = Input(data=request.data)
        serializer.is_valid(raise_exception=True)
        ids = serializer.validated_data['charge_ids']
        charges = list(booking.stay_charges.filter(pk__in=ids).order_by('number'))
        if len(charges) != len(ids):
            raise ValidationError({'charge_ids': 'Every selected charge must belong to this booking.'})
        if any(charge.status == 'cancelled' for charge in charges):
            raise ValidationError({'charge_ids': 'Cancelled charges cannot be invoiced.'})
        for charge in charges:
            charge.booking = booking
        invoices = [issue_combined_invoice(charges)]
        from booking.serializers import InvoiceSerializer
        return success({'booking_id': str(booking.pk), 'charge_ids': [str(c.pk) for c in charges],
            'invoice': InvoiceSerializer(invoices[0], context={'request': request}).data,
            'invoices': InvoiceSerializer(invoices, many=True, context={'request': request}).data,
            'selected_total': sum(invoice.balance for invoice in invoices),
            'payment_section': payment_section(booking, request)})


class PMSSettleSelectedView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    @transaction.atomic
    def post(self, request, booking_id):
        booking = scoped_booking(request, booking_id)
        class Input(PMSChargeSelectionInput):
            provider = serializers.ChoiceField(choices=['cash', 'mmqr', 'other'])
            amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0)
            provider_reference = serializers.CharField(required=False, allow_blank=True, default='')
        serializer = Input(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        def settle():
            require_in_house(booking)
            charges, invoices, total = selected_payment_sources(booking, data)
            if data['amount'] != total:
                raise ValidationError({'amount': 'Amount must equal the current total balance of the selected items.'})
            unbilled = [charge for charge in charges if charge.invoice_id is None]
            if unbilled:
                invoices.append(issue_combined_invoice(unbilled))
            from booking.services import record_payment
            from booking.serializers import InvoiceSerializer, PaymentSerializer
            payments = []
            for invoice in invoices:
                if invoice.balance > 0:
                    payment = record_payment(booking, {'provider': data['provider'],
                        'provider_reference': data['provider_reference'], 'invoice_id': invoice.pk,
                        'amount': invoice.balance, 'payment_type': Payment.Type.BALANCE,
                        'status': Payment.Status.PAID}, auto_assign=False)
                    payments.append(payment)
            booking.refresh_from_db()
            fresh_invoices = booking.invoices.filter(pk__in=[invoice.pk for invoice in invoices]).order_by('issued_at', 'id')
            return {'booking_id': str(booking.pk), 'selected_total': total,
                'charge_ids': [str(charge.pk) for charge in charges],
                'invoices': InvoiceSerializer(fresh_invoices, many=True, context={'request': request}).data,
                'payments': PaymentSerializer(payments, many=True, context={'request': request}).data,
                'payment_section': payment_section(booking, request)}
        return success(idempotent_operation(booking, request.headers.get('Idempotency-Key'),
            dict(data, operation='settle_selected'), settle))


class PMSInvoiceReversePaymentsView(APIView):
    permission_classes = [HasBookingAdminKey]
    business_scoped = True

    @transaction.atomic
    def post(self, request, booking_id, invoice_id):
        booking = scoped_booking(request, booking_id)
        class Input(serializers.Serializer):
            reason = serializers.CharField(max_length=1000, allow_blank=False)
        serializer = Input(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        def reverse():
            from booking.pms_payment_reversal import reverse_invoice_payments
            from booking.serializers import InvoiceSerializer, PaymentSerializer
            from booking.views import _core_user_id
            invoice = get_object_or_404(Invoice.objects.select_for_update(), pk=invoice_id, booking=booking)
            payments, amount = reverse_invoice_payments(booking, invoice, data['reason'], _core_user_id(request))
            booking.refresh_from_db()
            invoice.refresh_from_db()
            return {'booking_id': str(booking.pk), 'invoice_id': str(invoice.pk),
                'reversed_amount': amount, 'payment_status': 'unpaid',
                'booking_amount_paid': booking.amount_paid,
                'invoice': InvoiceSerializer(invoice, context={'request': request}).data,
                'reversed_payments': PaymentSerializer(payments, many=True, context={'request': request}).data,
                'payment_section': payment_section(booking, request)}
        return success(idempotent_operation(booking, request.headers.get('Idempotency-Key'),
            {'operation': 'reverse_invoice_payments', 'invoice_id': str(invoice_id), **data}, reverse))
