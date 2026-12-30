from decimal import Decimal
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from pypdf import PdfReader
from booking.models import (Booking, BookingRoom, Hotel, PhysicalRoom, RoomAssignment, Guest,
    PMSStayCharge, PMSPaymentOperation, Payment, Invoice)
from booking.services import create_invoice, record_payment


@override_settings(BOOKING_ADMIN_API_KEY='test-charge-key',BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class PMSStayChargeTests(TestCase):
    def setUp(self):
        from booking.tests import BookingServiceTests
        BookingServiceTests.setUp(self)
        self.booking=Booking.objects.create(hotel=self.hotel,source='pms',reference='IN-HOUSE',
            inventory_mode='physical_room',status='checked_in',check_in=timezone.localdate(),
            check_out=timezone.localdate()+timedelta(days=2),currency='MMK',
            grand_total=100000,room_total=100000,contact_name='Test Guest',contact_phone='09123456789')
        booked=BookingRoom.objects.create(booking=self.booking,room_type=self.room_type,rate_plan=self.rate_plan,total=100000)
        self.room=PhysicalRoom.objects.create(hotel=self.hotel,room_type=self.room_type,room_number='P1',status='occupied')
        self.assignment=RoomAssignment.objects.create(booking_room=booked,physical_room=self.room)
        Guest.objects.create(booking=self.booking,name='Test Guest',is_primary=True)
        self.room_invoice=create_invoice(self.booking,'room_booking',[{'description':'Room','quantity':1,'unit_price':100000,'metadata':{'line_type':'room'}}])
        record_payment(self.booking,{'invoice_id':self.room_invoice.pk,'provider':'cash','status':'paid','amount':Decimal(100000)},auto_assign=False)
        self.booking.refresh_from_db()
        from booking.models import DailyInventory
        for offset in range(2):
            DailyInventory.objects.update_or_create(room_type=self.room_type,stay_date=self.booking.check_in+timedelta(days=offset),
                defaults={'total_rooms':3,'reserved_rooms':1,'held_rooms':0})
        self.client=APIClient()
        self.headers={'HTTP_X_BOOKING_ADMIN_KEY':'test-charge-key','HTTP_X_BOOKING_BUSINESS_ID':'77'}
        self.base=f'/api/v1/admin/bookings/{self.booking.pk}/'
        self.payload={'lines':[{'description':'Beer Can','quantity':2,'unit_price':2500}],
            'discount':{'mode':'fixed','value':500},'adjustment':{'operation':'subtract','mode':'fixed','value':200},'taxes':[{'name':'Service Tax','amount':100}]}

    def post(self,path,data=None,**headers):
        return self.client.post(self.base+path,data or {},format='json',**dict(self.headers,**headers))

    def add(self,payload=None):
        response=self.post('charges/',payload or self.payload)
        self.assertEqual(response.status_code,201,response.data)
        return PMSStayCharge.objects.get(pk=response.data['data']['id'])

    def section(self):
        response=self.client.get(f'/api/v1/admin/physical-rooms/{self.room.pk}/',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        return response.data['data']['current_booking']['payment_section']

    def issue(self,charge):
        response=self.post(f'charges/{charge.pk}/issue-invoice/')
        self.assertEqual(response.status_code,200,response.data)
        charge.refresh_from_db()
        return charge.invoice

    def test_save_only_charge_without_invoice_or_changing_paid_booking(self):
        charge=self.add()
        self.assertEqual(charge.total,4400)
        self.assertIsNone(charge.invoice_id)
        self.assertEqual(self.booking.invoices.count(),1)
        self.booking.refresh_from_db();self.assertEqual(self.booking.grand_total,100000)
        section=self.section()
        self.assertEqual([x['type'] for x in section['items']],['receipt','charge'])
        self.assertEqual(section['outstanding_balance'],4400)
        self.assertFalse(section['can_check_out'])
        self.assertEqual(section['items'][0]['balance'],0)
        detail=self.client.get(self.base+'charges/',**self.headers)
        self.assertEqual(len(detail.data['data']),1)

    def test_issue_idempotent_frozen_and_not_double_counted(self):
        charge=self.add();invoice=self.issue(charge)
        again=self.issue(charge)
        self.assertEqual(invoice.pk,again.pk)
        self.assertEqual(invoice.total,4400)
        self.assertEqual(self.booking.invoices.count(),2)
        self.booking.refresh_from_db();self.assertEqual(self.booking.grand_total,104400)
        self.assertEqual([x['type'] for x in self.section()['items']],['receipt','invoice'])
        self.assertEqual(self.section()['outstanding_balance'],4400)
        for method in ('patch','delete'):
            response=getattr(self.client,method)(self.base+f'charges/{charge.pk}/',{},format='json',**self.headers)
            self.assertEqual(response.status_code,404,response.data)

    def test_partial_full_payment_receipts_and_replay(self):
        charge=self.add();invoice=self.issue(charge)
        payload={'invoice_id':str(invoice.pk),'provider':'cash','payment_type':'deposit','amount':2000,'status':'paid'}
        response=self.post('payment/',payload,HTTP_IDEMPOTENCY_KEY='partial-1')
        self.assertEqual(response.status_code,201,response.data)
        response=self.post('payment/',payload,HTTP_IDEMPOTENCY_KEY='partial-1')
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(invoice.receipts.count(),1)
        card=self.section()['items'][-1]
        self.assertEqual(card['type'],'invoice');self.assertEqual(card['status'],'partially_paid')
        self.assertEqual(card['balance'],2400);self.assertEqual(len(card['receipts']),1)
        self.assertEqual(card['balance_label'],'Remaining Balance')
        response=self.post('payment/',{'invoice_id':str(invoice.pk),'provider':'cash','payment_type':'balance','amount':2400},HTTP_IDEMPOTENCY_KEY='final-1')
        self.assertEqual(response.status_code,201,response.data)
        card=self.section()['items'][-1]
        self.assertEqual(card['type'],'receipt');self.assertEqual(len(card['receipts']),2)
        self.assertEqual(card['amount_paid'],4400);self.assertEqual(card['balance'],0)
        self.assertTrue(self.section()['can_check_out'])
        changed=self.post('payment/',dict(payload,amount=1000),HTTP_IDEMPOTENCY_KEY='partial-1')
        self.assertEqual(changed.status_code,400,changed.data)

    def test_checkout_rejects_unbilled_and_open_invoice_then_allows_paid(self):
        charge=self.add()
        for operation,data in [('check-out/',{}),('check-out-room/',{'assignment_id':self.assignment.pk})]:
            self.assertEqual(self.post(operation,data).status_code,400)
        self.issue(charge)
        self.assertEqual(self.post('check-out/').status_code,400)
        response=self.post('settle-all/',{'provider':'cash','amount':4400},HTTP_IDEMPOTENCY_KEY='pay-all')
        self.assertEqual(response.status_code,200,response.data)
        response=self.post('check-out/')
        self.assertEqual(response.status_code,200,response.data)
        self.booking.refresh_from_db();self.assertEqual(self.booking.status,'checked_out')

    def test_settle_all_mixes_unbilled_and_part_paid_invoice_atomically(self):
        first=self.add();invoice=self.issue(first)
        record_payment(self.booking,{'invoice_id':invoice.pk,'provider':'cash','amount':Decimal(2000),'status':'paid'},auto_assign=False)
        second=self.add({'lines':[{'description':'Laundry','unit_price':2500}]})
        self.assertEqual(self.section()['outstanding_balance'],4900)
        count=Payment.objects.count()
        data={'provider':'cash','amount':4900}
        response=self.post('settle-all/',data,HTTP_IDEMPOTENCY_KEY='all-1')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(len(response.data['data']['payments']),2)
        self.assertEqual(self.section()['outstanding_balance'],0)
        self.assertEqual(self.post('settle-all/',data,HTTP_IDEMPOTENCY_KEY='all-1').status_code,200)
        self.assertEqual(Payment.objects.count(),count+2)
        self.assertEqual(self.post('settle-all/',dict(data,amount=1),HTTP_IDEMPOTENCY_KEY='all-1').status_code,400)
        self.assertEqual(PMSPaymentOperation.objects.filter(key='all-1').count(),1)

    def test_stale_amount_missing_key_and_injected_error_do_not_partially_settle(self):
        self.add();second=self.add()
        count=Invoice.objects.count()
        self.assertEqual(self.post('settle-all/',{'provider':'cash','amount':8800}).status_code,400)
        self.assertEqual(self.post('settle-all/',{'provider':'cash','amount':1},HTTP_IDEMPOTENCY_KEY='stale').status_code,400)
        from rest_framework.exceptions import ValidationError
        with patch('booking.services.record_payment',side_effect=ValidationError('Simulated failure')):
            response=self.post('settle-all/',{'provider':'cash','amount':8800},HTTP_IDEMPOTENCY_KEY='failed')
        self.assertEqual(response.status_code,400,response.data)
        self.assertEqual(Invoice.objects.count(),count)
        self.assertEqual(PMSStayCharge.objects.filter(status='unbilled').count(),2)
        self.assertFalse(PMSPaymentOperation.objects.filter(key='failed').exists())

    def test_edit_cancel_numbering_and_signed_adjustment(self):
        first=self.add()
        response=self.client.patch(self.base+f'charges/{first.pk}/',{'adjustment':{'operation':'add','mode':'fixed','value':500}},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        first.refresh_from_db();self.assertEqual(first.total,5100)
        self.assertEqual(self.client.delete(self.base+f'charges/{first.pk}/',**self.headers).status_code,200)
        second=self.add();self.assertEqual(second.number,2)
        invoice=self.issue(second)
        self.assertEqual(invoice.lines.get(metadata__line_type='adjustment').total,-200)
        self.assertEqual(self.section()['outstanding_balance'],4400)

    def test_invalid_totals_and_unauthorized_or_other_business(self):
        for payload in [dict(self.payload,adjustment=-10000),{'lines':[]},{'lines':[{'description':'Bad','unit_price':-1}]}]:
            self.assertEqual(self.post('charges/',payload).status_code,400)
        other=Hotel.objects.create(core_business_id=999,name='Other')
        response=self.client.get(self.base+'charges/',HTTP_X_BOOKING_ADMIN_KEY='test-charge-key',HTTP_X_BOOKING_BUSINESS_ID='999')
        self.assertEqual(response.status_code,404)
        self.assertEqual(self.client.get(self.base+'charges/').status_code,403)
        self.assertFalse(PMSStayCharge.objects.exists())

    def test_new_charge_after_settlement_blocks_checkout_and_zero_charge_can_be_resolved(self):
        self.assertTrue(self.section()['can_check_out'])
        charge=self.add({'lines':[{'description':'Complimentary','unit_price':0}]})
        self.assertFalse(self.section()['can_check_out'])
        response=self.post('settle-all/',{'provider':'cash','amount':0},HTTP_IDEMPOTENCY_KEY='zero')
        self.assertEqual(response.status_code,200,response.data)
        self.assertTrue(self.section()['can_check_out'])
        self.assertEqual(len(response.data['data']['payments']),0)
        self.assertEqual(self.section()['items'][-1]['type'],'invoice')

    def test_closed_and_hourly_bookings_cannot_add_charges(self):
        for source,status in [('pms','checked_out'),('pms','confirmed'),('hourly','checked_in')]:
            Booking.objects.filter(pk=self.booking.pk).update(source=source,status=status)
            response=self.post('charges/')
            self.assertIn(response.status_code,[400,404],response.data)
        self.assertFalse(PMSStayCharge.objects.exists())

    def test_service_invoice_pdf_totals_and_balance_labels(self):
        from booking.booking_services.receipt import build_invoice_snapshot,render_invoice_pdf
        invoice=self.issue(self.add())
        snapshot=build_invoice_snapshot(invoice)
        self.assertEqual(Decimal(snapshot['invoice']['invoice_total']),4400)
        text='\n'.join(p.extract_text() for p in PdfReader(BytesIO(render_invoice_pdf(snapshot))).pages)
        self.assertIn('Beer Can',text);self.assertIn('Amount Due',text)
        self.assertIn('4,400',text)

    def test_percentage_rules_use_same_pre_tax_subtotal_and_reprice_on_patch(self):
        payload=dict(self.payload,discount={'mode':'percentage','value':10},
            adjustment={'operation':'add','mode':'percentage','value':5,'description':'Extra service'})
        charge=self.add(payload)
        self.assertEqual(charge.discount_total,500)
        self.assertEqual(charge.adjustment,250)
        self.assertEqual(charge.total,4850)
        response=self.client.patch(self.base+f'charges/{charge.pk}/',
            {'lines':[{'description':'Beer Can','quantity':4,'unit_price':2500}]},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['discount'],{'mode':'percentage','value':10.0})
        charge.refresh_from_db()
        self.assertEqual(charge.discount_total,1000)
        self.assertEqual(charge.adjustment,500)
        self.assertEqual(charge.total,9600)
        invoice=self.issue(charge)
        self.assertEqual(invoice.total,9600)
        self.assertEqual(invoice.lines.get(metadata__line_type='adjustment').description,'Extra service')
        from booking.serializers import InvoiceSerializer
        groups=InvoiceSerializer(invoice).data['charge_groups']
        self.assertEqual(groups['discount']['mode'],'percentage')
        self.assertEqual(groups['adjustment']['operation'],'add')

    def test_rule_validation_clear_and_legacy_fixed_inputs(self):
        for data in [dict(self.payload,discount={'mode':'percentage','value':101}),
            dict(self.payload,adjustment={'operation':'subtract','mode':'percentage','value':101}),
            dict(self.payload,adjustment={'operation':'invalid','mode':'fixed','value':1}),
            dict(self.payload,discount={'mode':'fixed','value':0}),
            dict(self.payload,discount={'mode':'fixed','value':9999})]:
            self.assertEqual(self.post('charges/',data).status_code,400)
        charge=self.add()
        response=self.client.patch(self.base+f'charges/{charge.pk}/',{'discount':None,'adjustment':None},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertIsNone(response.data['data']['discount'])
        self.assertIsNone(response.data['data']['adjustment'])
        self.assertEqual(response.data['data']['total'],5100)
        legacy=self.add({'lines':[{'description':'Legacy','unit_price':5000}], 'discount_total':500,'adjustment':-200})
        self.assertEqual(legacy.total,4300)
        self.assertEqual(legacy.adjustment_rule['operation'],'subtract')

    def test_rule_backfill_preserves_preexisting_fixed_totals(self):
        from django.apps import apps
        from django.db import connection
        from types import SimpleNamespace
        from importlib import import_module
        charge=self.add()
        PMSStayCharge.objects.filter(pk=charge.pk).update(discount_rule=None,adjustment_rule=None)
        migration=import_module('booking.migrations.0102_pmsstaycharge_adjustment_rule_and_more')
        migration.preserve_fixed_rules(apps,SimpleNamespace(connection=connection))
        charge.refresh_from_db()
        self.assertEqual(charge.total,4400)
        self.assertEqual(charge.discount_rule,{'mode':'fixed','value':'500.00'})
        self.assertEqual(charge.adjustment_rule['operation'],'subtract')
        response=self.client.patch(self.base+f'charges/{charge.pk}/',{'note':'After migration'},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['total'],4400)

    def test_continue_payment_saves_and_returns_issued_invoice_without_payment(self):
        before_payments=Payment.objects.count()
        payload=dict(self.payload,issue_invoice=True)
        response=self.post('charges/',payload,HTTP_IDEMPOTENCY_KEY='continue-payment')
        self.assertEqual(response.status_code,201,response.data)
        data=response.data['data']
        self.assertEqual(data['status'],'invoiced')
        self.assertEqual(data['invoice_id'],data['invoice']['id'])
        self.assertEqual(data['invoice']['total'],4400)
        self.assertFalse(data['can_edit'])
        self.assertIn('invoice_pdf_url',data['invoice'])
        self.assertEqual(Payment.objects.count(),before_payments)
        self.assertEqual([x['type'] for x in self.section()['items']],['receipt','invoice'])
        replay=self.post('charges/',payload,HTTP_IDEMPOTENCY_KEY='continue-payment')
        self.assertEqual(replay.status_code,201,replay.data)
        self.assertEqual(replay.data['data']['invoice_id'],data['invoice_id'])
        self.assertEqual(PMSStayCharge.objects.count(),1)
        self.assertEqual(self.booking.invoices.count(),2)
        self.assertEqual(self.post('charges/',dict(payload,note='Different'),HTTP_IDEMPOTENCY_KEY='continue-payment').status_code,400)

    def test_continue_payment_updates_existing_draft_and_is_replayable_after_issue(self):
        charge=self.add()
        url=self.base+f'charges/{charge.pk}/'
        payload={'issue_invoice':True,'discount':{'mode':'fixed','value':1000}}
        response=self.client.patch(url,payload,format='json',**self.headers,HTTP_IDEMPOTENCY_KEY='update-continue')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['invoice']['total'],3900)
        replay=self.client.patch(url,payload,format='json',**self.headers,HTTP_IDEMPOTENCY_KEY='update-continue')
        self.assertEqual(replay.status_code,200,replay.data)
        self.assertEqual(replay.data['data']['invoice_id'],response.data['data']['invoice_id'])
        self.assertEqual(self.booking.invoices.count(),2)

    def test_invoice_issue_failure_rolls_back_charge_save(self):
        from rest_framework.exceptions import ValidationError
        before=self.booking.invoices.count()
        with patch('booking.pms_charge_views.issue_invoice',side_effect=ValidationError('Simulated issue failure')):
            response=self.post('charges/',dict(self.payload,issue_invoice=True),HTTP_IDEMPOTENCY_KEY='failed-continue')
        self.assertEqual(response.status_code,400,response.data)
        self.assertEqual(PMSStayCharge.objects.count(),0)
        self.assertEqual(self.booking.invoices.count(),before)
        self.assertFalse(PMSPaymentOperation.objects.filter(key='failed-continue').exists())

    def test_select_one_charge_and_settle_only_that_charge(self):
        charges=[self.add({'lines':[{'description':f'Charge {n}','unit_price':amount}]}) for n,amount in enumerate([2500,5000,3500],1)]
        section=self.section()
        self.assertEqual(section['selectable_count'],3)
        self.assertEqual(section['selectable_balance'],11000)
        self.assertFalse(section['items'][0]['is_selectable'])
        first=next(x for x in section['items'] if x.get('charge_id')==str(charges[0].pk))
        self.assertEqual(first['selection_type'],'charge')
        self.assertEqual(first['selection_id'],str(charges[0].pk))
        response=self.post('settle-selected/',{'charge_ids':[str(charges[0].pk)],'provider':'cash','amount':2500},HTTP_IDEMPOTENCY_KEY='select-first')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(len(response.data['data']['payments']),1)
        self.assertEqual(response.data['data']['payment_section']['outstanding_balance'],8500)
        for charge in charges[1:]:
            charge.refresh_from_db();self.assertIsNone(charge.invoice_id)
            self.assertEqual(charge.status,'unbilled')
        self.assertEqual(self.booking.invoices.count(),2)
        self.assertEqual(self.section()['selectable_count'],2)
        self.assertFalse(self.section()['can_check_out'])

    def test_issue_selected_invoices_without_paying_is_idempotent(self):
        charges=[self.add(),self.add(),self.add()]
        before=Payment.objects.count()
        payload={'charge_ids':[str(charges[0].pk),str(charges[2].pk)]}
        response=self.post('charges/issue-invoices/',payload)
        self.assertEqual(response.status_code,200,response.data)
        ids=[x['id'] for x in response.data['data']['invoices']]
        self.assertEqual(len(ids),1)
        self.assertEqual(Payment.objects.count(),before)
        repeated=self.post('charges/issue-invoices/',payload)
        self.assertEqual([x['id'] for x in repeated.data['data']['invoices']],ids)
        self.assertEqual(self.booking.invoices.count(),2)
        charges[1].refresh_from_db();self.assertIsNone(charges[1].invoice_id)
        section=self.section()
        card=next(x for x in section['items'] if str(charges[0].pk) in x.get('charge_ids', []))
        self.assertEqual(card['selection_type'],'invoice')
        self.assertEqual(card['selection_id'],ids[0])
        self.assertEqual(card['charge_titles'],['Charge (1)', 'Charge (3)'])

    def test_selected_mixed_draft_and_partial_invoice_replay_and_order_independence(self):
        partial=self.add();invoice=self.issue(partial)
        record_payment(self.booking,{'invoice_id':invoice.pk,'amount':Decimal(2000),'provider':'cash','status':'paid'},auto_assign=False)
        draft=self.add({'lines':[{'description':'Laundry','unit_price':2500}]})
        untouched=self.add()
        payload={'charge_ids':[str(draft.pk)],'invoice_ids':[str(invoice.pk)],'provider':'cash','amount':4900}
        before=Payment.objects.count()
        response=self.post('settle-selected/',payload,HTTP_IDEMPOTENCY_KEY='mixed-selected')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(len(response.data['data']['payments']),2)
        self.assertEqual(response.data['data']['payment_section']['outstanding_balance'],4400)
        replay=self.post('settle-selected/',payload,HTTP_IDEMPOTENCY_KEY='mixed-selected')
        self.assertEqual(replay.status_code,200,replay.data)
        self.assertEqual(Payment.objects.count(),before+2)
        untouched.refresh_from_db();self.assertIsNone(untouched.invoice_id)
        changed=self.post('settle-selected/',dict(payload,amount=1),HTTP_IDEMPOTENCY_KEY='mixed-selected')
        self.assertEqual(changed.status_code,400)

    def test_selected_validation_is_atomic_and_prevents_double_counting(self):
        first=self.add();second=self.add()
        invoice=self.issue(first)
        before_invoices=self.booking.invoices.count();before_payments=Payment.objects.count()
        payloads=[
            {'charge_ids':[],'invoice_ids':[],'amount':0},
            {'charge_ids':[str(second.pk),str(second.pk)],'amount':8800},
            {'charge_ids':[str(first.pk)],'invoice_ids':[str(invoice.pk)],'amount':8800},
            {'charge_ids':[str(second.pk)],'amount':1},
            {'invoice_ids':[str(self.room_invoice.pk)],'amount':0}]
        for n,payload in enumerate(payloads):
            response=self.post('settle-selected/',dict(payload,provider='cash'),HTTP_IDEMPOTENCY_KEY=f'bad-{n}')
            self.assertEqual(response.status_code,400,response.data)
        self.assertEqual(self.booking.invoices.count(),before_invoices)
        self.assertEqual(Payment.objects.count(),before_payments)
        second.refresh_from_db();self.assertIsNone(second.invoice_id)
        self.assertEqual(self.post('settle-selected/',{'charge_ids':[str(second.pk)],'provider':'cash','amount':4400}).status_code,400)

    def test_selected_foreign_booking_ids_and_cancelled_charges_are_rejected(self):
        other_booking=Booking.objects.create(hotel=self.hotel,source='pms',reference='OTHER',status='checked_in',check_in=self.booking.check_in,check_out=self.booking.check_out)
        other=PMSStayCharge.objects.create(booking=other_booking,number=1,total=100)
        charge=self.add()
        self.client.delete(self.base+f'charges/{charge.pk}/',**self.headers)
        for ids in [[str(other.pk)],[str(charge.pk)]]:
            self.assertEqual(self.post('charges/issue-invoices/',{'charge_ids':ids}).status_code,400)
            self.assertEqual(self.post('settle-selected/',{'charge_ids':ids,'amount':100,'provider':'cash'},HTTP_IDEMPOTENCY_KEY='foreign-'+ids[0]).status_code,400)
        self.assertEqual(other.status,'unbilled')

    def test_selected_issue_or_payment_failure_rolls_back_whole_batch(self):
        charges=[self.add(),self.add()]
        before=self.booking.invoices.count()
        from rest_framework.exceptions import ValidationError
        with patch('booking.services.record_payment',side_effect=ValidationError('Payment failure')):
            response=self.post('settle-selected/',{'charge_ids':[str(c.pk) for c in charges],'provider':'cash','amount':8800},HTTP_IDEMPOTENCY_KEY='selected-failure')
        self.assertEqual(response.status_code,400,response.data)
        self.assertEqual(self.booking.invoices.count(),before)
        self.assertFalse(PMSStayCharge.objects.filter(invoice__isnull=False).exists())
        self.assertFalse(PMSPaymentOperation.objects.filter(key='selected-failure').exists())

    def test_already_issued_charge_ids_can_be_selected_for_payment(self):
        charge=self.add();invoice=self.issue(charge)
        response=self.post('settle-selected/',{'charge_ids':[str(charge.pk)],'provider':'cash','amount':4400},HTTP_IDEMPOTENCY_KEY='issued-charge-selected')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(len(response.data['data']['payments']),1)
        self.assertEqual(self.booking.invoices.count(),2)
        self.assertEqual(response.data['data']['invoices'][0]['id'],str(invoice.pk))
        self.assertTrue(self.section()['can_check_out'])

    def test_combined_selected_invoice_preserves_rules_and_one_payment_receipt(self):
        charges = [self.add(), self.add(), self.add()]
        before = Payment.objects.count()
        payload = {'charge_ids': [str(c.pk) for c in charges[:2]], 'provider': 'cash', 'amount': 8800}
        response = self.post('settle-selected/', payload, HTTP_IDEMPOTENCY_KEY='combined')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data['data']['invoices']), 1)
        self.assertEqual(len(response.data['data']['payments']), 1)
        self.assertEqual(Payment.objects.count(), before + 1)
        for c in charges: c.refresh_from_db()
        self.assertEqual(charges[0].invoice_id, charges[1].invoice_id)
        self.assertIsNone(charges[2].invoice_id)
        invoice = charges[0].invoice
        self.assertEqual(invoice.total, 8800)
        self.assertEqual(invoice.discount_total, 1000)
        self.assertEqual(invoice.tax_total, 200)
        self.assertEqual(invoice.lines.count(), 4)
        self.assertEqual(len(invoice.charge_snapshot['stay_charges']), 2)
        self.assertEqual(self.section()['outstanding_balance'], 4400)
        self.assertEqual(self.post('settle-selected/', payload, HTTP_IDEMPOTENCY_KEY='combined').data, response.data)
        self.assertEqual(Payment.objects.count(), before + 1)

    def test_distinct_issued_invoices_cannot_be_merged(self):
        first, second = self.add(), self.add()
        self.issue(first); self.issue(second)
        before = self.booking.invoices.count()
        response = self.post('charges/issue-invoices/', {'charge_ids': [str(first.pk), str(second.pk)]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.booking.invoices.count(), before)

    def test_settle_all_combines_unbilled_charges(self):
        charges = [self.add(), self.add()]
        response = self.post('settle-all/', {'provider': 'cash', 'amount': 8800}, HTTP_IDEMPOTENCY_KEY='all-combined')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data['data']['payments']), 1)
        self.assertEqual(self.booking.invoices.count(), 2)
        for c in charges: c.refresh_from_db()
        self.assertEqual(charges[0].invoice_id, charges[1].invoice_id)
