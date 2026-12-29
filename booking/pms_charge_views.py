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
from booking.pms_charges import StayChargeInput, charge_values, charge_data, issue_invoice, payment_section, require_in_house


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

    @transaction.atomic
    def post(self,request,booking_id,charge_id=None):
        if charge_id:
            from rest_framework.exceptions import MethodNotAllowed
            raise MethodNotAllowed(request.method)
        booking=scoped_booking(request,booking_id)
        require_in_house(booking)
        serializer=StayChargeInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data=charge_values(dict(serializer.validated_data,_currency=booking.currency))
        number=(booking.stay_charges.aggregate(n=Max('number'))['n'] or 0)+1
        charge=PMSStayCharge.objects.create(booking=booking,number=number,**data)
        return success(charge_data(charge),status=201,status_code=201)

    @transaction.atomic
    def patch(self,request,booking_id,charge_id=None):
        if charge_id is None:
            from rest_framework.exceptions import MethodNotAllowed
            raise MethodNotAllowed(request.method)
        booking=scoped_booking(request,booking_id)
        require_in_house(booking)
        charge=get_object_or_404(PMSStayCharge,booking=booking,pk=charge_id,status='unbilled')
        serializer=StayChargeInput(data=request.data,partial=True)
        serializer.is_valid(raise_exception=True)
        for key,value in charge_values(serializer.validated_data,charge).items():setattr(charge,key,value)
        charge.save()
        return success(charge_data(charge))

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
            for charge in booking.stay_charges.filter(status='unbilled').order_by('number'):
                charge.booking=booking
                issue_invoice(charge)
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
