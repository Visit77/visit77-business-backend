from decimal import Decimal
from unittest.mock import patch
from django.test import TestCase, override_settings
from rest_framework.exceptions import ValidationError
from booking.models import Booking, Invoice, Payment, PMSPaymentOperation
from booking.services import create_invoice, record_payment, _replace_invoice_lines


@override_settings(BOOKING_ADMIN_API_KEY='test-charge-key',BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class PMSPaymentReversalTests(TestCase):
    def setUp(self):
        from booking.test_pms_stay_charges import PMSStayChargeTests
        self.f=PMSStayChargeTests();self.f.setUp()
        self.booking=self.f.booking
        self.invoice=create_invoice(self.booking,'extra_service',[
            {'description':'Service','quantity':1,'unit_price':27500,'metadata':{'line_type':'manual_charge'}}],
            charge_scope='pms',add_to_booking_total=True)
        self.payments=[record_payment(self.booking,{'invoice_id':self.invoice.pk,'provider':'cash',
            'amount':Decimal(value),'status':'paid'},auto_assign=False) for value in ('10000','17500')]
        self.path=f'invoices/{self.invoice.pk}/reverse-payments/'

    def reverse(self,key='reverse-1',reason='Wrong payment entry'):
        return self.f.post(self.path,{'reason':reason},HTTP_IDEMPOTENCY_KEY=key,HTTP_X_CORE_USER_ID='42')

    def test_reverse_all_invoice_payments_to_unpaid_preserves_other_payments_and_history(self):
        snapshots=[p.receipt_snapshot for p in self.payments]
        response=self.reverse()
        self.assertEqual(response.status_code,200,response.data)
        data=response.data['data']
        self.assertEqual(Decimal(data['reversed_amount']),27500)
        self.assertEqual(data['payment_status'],'unpaid')
        self.assertEqual(data['invoice']['status'],'open')
        self.assertEqual(Decimal(data['invoice']['balance']),27500)
        self.assertEqual(Decimal(data['booking_amount_paid']),100000)
        self.assertEqual(len(data['reversed_payments']),2)
        self.invoice.refresh_from_db(); self.booking.refresh_from_db()
        self.assertEqual(self.invoice.paid_amount,0)
        self.assertEqual(self.booking.amount_paid,100000)
        self.assertEqual(self.f.room_invoice.paid_amount,100000)
        for payment,snapshot in zip(self.payments,snapshots):
            payment.refresh_from_db()
            self.assertEqual(payment.status,'reversed')
            self.assertEqual(payment.refunded_amount,0)
            self.assertEqual(payment.receipt_snapshot,snapshot)
            self.assertTrue(payment.receipt_number)
            self.assertEqual(payment.metadata['pms_reversal']['actor_core_user_id'],42)
        # The total can now be corrected below the original paid amount.
        _replace_invoice_lines(self.invoice,[{'description':'Corrected','quantity':1,'unit_price':22000}])
        self.assertEqual(self.invoice.balance,22000)
        new_payment=record_payment(self.booking,{'invoice_id':self.invoice.pk,'provider':'cash',
            'amount':22000,'status':'paid'},auto_assign=False)
        self.assertNotIn(new_payment.pk,[p.pk for p in self.payments])
        self.assertEqual(self.invoice.paid_amount,22000)

    def test_replay_does_not_reverse_a_new_payment_and_changed_request_is_rejected(self):
        original=self.reverse()
        record_payment(self.booking,{'invoice_id':self.invoice.pk,'provider':'cash','amount':27500,'status':'paid'},auto_assign=False)
        repeated=self.reverse()
        self.assertEqual(repeated.data,original.data)
        self.invoice.refresh_from_db();self.assertEqual(self.invoice.paid_amount,27500)
        self.assertEqual(self.reverse(reason='Different').status_code,400)
        self.assertEqual(PMSPaymentOperation.objects.filter(key='reverse-1').count(),1)

    def test_partially_refunded_payment_reverses_only_net_paid_without_faking_refund(self):
        payment=self.payments[0]
        payment.status='partially_refunded';payment.refunded_amount=2500
        payment.save(update_fields=['status','refunded_amount'])
        response=self.reverse()
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(Decimal(response.data['data']['reversed_amount']),25000)
        payment.refresh_from_db();self.assertEqual(payment.refunded_amount,2500)
        self.assertEqual(payment.metadata['pms_reversal']['previous_status'],'partially_refunded')

    def test_ota_scope_and_hourly_and_gateway_payments_are_rejected_atomically(self):
        self.invoice.charge_scope='ota';self.invoice.save(update_fields=['charge_scope'])
        self.assertEqual(self.reverse().status_code,400)
        self.invoice.charge_scope='pms';self.invoice.save(update_fields=['charge_scope'])
        self.booking.source='hourly';self.booking.save(update_fields=['source'])
        self.assertEqual(self.reverse().status_code,400)
        self.booking.source='pms';self.booking.save(update_fields=['source'])
        payment=self.payments[1];payment.provider='aya';payment.save(update_fields=['provider'])
        self.assertEqual(self.reverse().status_code,400)
        for p in self.payments:p.refresh_from_db();self.assertEqual(p.status,'paid')
        self.assertFalse(PMSPaymentOperation.objects.filter(key='reverse-1').exists())

    def test_input_scope_void_and_already_unpaid_guards(self):
        self.assertEqual(self.f.post(self.path,{'reason':'Wrong'}).status_code,400)
        self.assertEqual(self.f.post(self.path,{'reason':'   '},HTTP_IDEMPOTENCY_KEY='blank').status_code,400)
        denied=self.f.client.post(self.f.base+self.path,{'reason':'Wrong'},format='json',
            HTTP_X_BOOKING_ADMIN_KEY='test-charge-key',HTTP_X_BOOKING_BUSINESS_ID='999',HTTP_IDEMPOTENCY_KEY='other')
        self.assertEqual(denied.status_code,404)
        self.invoice.status='void';self.invoice.save(update_fields=['status'])
        self.assertEqual(self.reverse().status_code,400)
        self.invoice.status='paid';self.invoice.save(update_fields=['status'])
        self.assertEqual(self.reverse().status_code,200)
        self.assertEqual(self.reverse(key='different-key').status_code,400)

    def test_reversed_receipt_detail_is_marked_and_invoice_receipt_summary_excludes_it(self):
        self.assertEqual(self.reverse().status_code,200)
        response=self.f.client.get(f'/api/v1/admin/receipts/{self.payments[0].pk}/',**self.f.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertTrue(response.data['data']['is_reversed'])
        self.assertEqual(response.data['data']['payment_status'],'reversed')
        from booking.serializers import InvoiceSerializer
        self.invoice.refresh_from_db()
        self.assertIsNone(InvoiceSerializer(self.invoice).data['latest_receipt_summary'])

    def test_failure_rolls_back_all_payment_statuses_and_operation(self):
        original=Payment.save
        def fail_second(payment,*args,**kwargs):
            if payment.pk==self.payments[1].pk and payment.status=='reversed':
                raise ValidationError('Simulated failure')
            return original(payment,*args,**kwargs)
        with patch.object(Payment,'save',fail_second):
            response=self.reverse()
        self.assertEqual(response.status_code,400,response.data)
        for p in self.payments:p.refresh_from_db();self.assertEqual(p.status,'paid')
        self.invoice.refresh_from_db();self.assertEqual(self.invoice.paid_amount,27500)
        self.assertFalse(PMSPaymentOperation.objects.filter(key='reverse-1').exists())

    def test_other_invoice_scope_closed_booking_and_reversed_payment_input_are_rejected(self):
        from booking.serializers import PaymentCreateSerializer
        serializer=PaymentCreateSerializer(data={'provider':'cash','amount':100,'status':'reversed'})
        self.assertFalse(serializer.is_valid())
        with self.assertRaises(ValidationError):
            record_payment(self.booking,{'invoice_id':self.invoice.pk,'provider':'cash','amount':100,'status':'reversed'},auto_assign=False)
        self.booking.status='checked_out';self.booking.save(update_fields=['status'])
        self.assertEqual(self.reverse().status_code,400)

    def test_reverse_does_not_leave_reversed_receipt_as_latest_booking_receipt(self):
        from booking.serializers import _latest_receipt_payment
        self.assertEqual(self.reverse().status_code,200)
        latest=_latest_receipt_payment(Booking.objects.get(pk=self.booking.pk))
        self.assertIsNotNone(latest)
        self.assertNotIn(latest.pk,[p.pk for p in self.payments])
