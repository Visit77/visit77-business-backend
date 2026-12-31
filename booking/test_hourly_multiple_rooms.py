from datetime import timedelta, timezone as datetime_timezone
from decimal import Decimal
from django.test import TestCase, override_settings
from booking.models import (RoomType, PhysicalRoom, HourlyRoom, HourlyPackageRoomType,
                            Booking, HourlyStay, Invoice, Payment)
from booking.hourly_services import restore_hourly_hold
from booking.serializers import InvoiceSerializer


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key',BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyMultipleRoomTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)
        self.other=RoomType.objects.create(hotel=self.hotel,core_room_type_id=88,name='Deluxe')
        HourlyPackageRoomType.objects.create(package=self.package,room_type=self.other)
        self.extra=PhysicalRoom.objects.create(hotel=self.hotel,room_type=self.other,room_number='D1')
        HourlyRoom.objects.create(physical_room=self.extra)
        self.selection={'hotel_id':self.hotel.pk,'rate_type':'hourly','start_at':self.start.isoformat(),
                        'duration_hours':3,'rooms':[
                            {'package_id':self.package.pk,'room_type_id':self.room_type.pk,'hourly_rate_id':self.rate.pk,'quantity':2},
                            {'package_id':self.package.pk,'room_type_id':self.other.pk,'hourly_rate_id':self.rate.pk,'quantity':1}]}
        self.contact={'contact_name':'Guest','contact_phone':'09'}
        self.hotel.ota_invoice_charges={'taxes':[{'title':'Tax','mode':'percentage','value':'10'}],
            'service_charges':[{'title':'Service charge','mode':'percentage','value':'5'},
                              {'title':'Per room','mode':'fixed','value':'100','calculation_basis':'per_room_per_night'}]}
        self.hotel.pms_invoice_charges = {'taxes': [{'title': 'PMS Tax', 'mode': 'percentage', 'value': '20'}], 'service_charges': []}
        self.hotel.save()

    def post(self,path,data,**extra):
        return self.client.post(self.base+path,data,format='json',**self.headers,**extra)

    def test_estimate_booking_invoice_and_guest_details_agree(self):
        estimate=self.post('estimate/',self.selection)
        self.assertEqual(estimate.status_code,200,estimate.data)
        quote=estimate.data['data']
        self.assertEqual(quote['quantity'],3)
        self.assertEqual(quote['room_total'],90000)
        self.assertEqual(quote['service_charge_total'],0)
        self.assertEqual(quote['tax_total'],0)
        self.assertEqual(quote['grand_total'],90000)
        response=self.post('bookings/',dict(self.selection,**self.contact),HTTP_IDEMPOTENCY_KEY='multi-test')
        self.assertEqual(response.status_code,201,response.data)
        booking=Booking.objects.get(pk=response.data['data']['id'])
        stay=booking.hourly_stay
        self.assertEqual(stay.quantity,3)
        self.assertEqual(stay.reservations.count(),3)
        self.assertEqual(set(stay.reservations.values_list('physical_room__room_type_id',flat=True)),{self.room_type.pk,self.other.pk})
        invoice=booking.invoices.get()
        self.assertEqual(invoice.total,Decimal('90000'))
        self.assertEqual(invoice.total,booking.grand_total)
        self.assertEqual(invoice.charge_snapshot, {'taxes': [], 'service_charges': []})
        self.assertEqual(invoice.tax_total, 0)
        self.assertEqual(invoice.lines.count(), 2)
        data=InvoiceSerializer(invoice).data
        self.assertEqual(len(data['charge_groups']['room_charges']['lines']),2)
        self.assertEqual(data['charge_groups']['room_charges']['lines'][0]['description'],
                         '2 x Hourly (3) x MMK 30,000')
        # Existing invoice metadata also renders compactly without rewriting money.
        line = invoice.lines.filter(metadata__line_type='room').first()
        line.metadata['display_description'] = 'old description with timestamps'
        line.save(update_fields=['metadata'])
        from booking.serializers import InvoiceLineSerializer
        self.assertEqual(InvoiceLineSerializer(line).data['description'],
                         '2 x Hourly (3) x MMK 30,000')

        self.assertEqual(data['invoice_details']['room_count'],3)
        self.assertEqual(data['invoice_details']['stay_type'],'hourly')
        from booking.booking_services.receipt import build_invoice_snapshot, render_invoice_pdf
        snapshot = build_invoice_snapshot(invoice)
        self.assertEqual(len(snapshot['booking']['rooms']), 2)
        self.assertEqual(snapshot['booking']['stay_type'], 'hourly')
        self.assertIn('Hourly Stay:', snapshot['booking']['stay_period_text'])
        self.assertTrue(render_invoice_pdf(snapshot).startswith(b'%PDF'))
        again=self.post('bookings/',dict(self.selection,**self.contact),HTTP_IDEMPOTENCY_KEY='multi-test')
        self.assertEqual(again.status_code,200)
        self.assertEqual(booking.invoices.count(),1)
        self.assertEqual(booking.guests.count(),1)
        token=booking.public_token
        detail=self.client.get(f'/api/v1/public/hourly/bookings/{token}/')
        self.assertEqual(len(detail.data['data']['rooms']),2)

    def test_one_unavailable_type_rejects_whole_booking(self):
        self.extra.status='occupied';self.extra.save()
        response=self.post('bookings/',dict(self.selection,**self.contact))
        self.assertEqual(response.status_code,400,response.data)
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(HourlyStay.objects.exists())
        self.assertFalse(Invoice.objects.exists())

    def test_duplicate_types_and_mixed_request_shapes_rejected(self):
        for data in [dict(self.selection,rooms=[self.selection['rooms'][0]]*2),
                     dict(self.selection,room_type_id=self.room_type.pk),
                     dict(self.selection,quantity=3)]:
            self.assertEqual(self.post('estimate/',data).status_code,400)

    def test_restore_expired_hold_reallocates_all_room_types(self):
        response=self.post('bookings/',dict(self.selection,**self.contact))
        self.assertEqual(response.status_code,201,response.data)
        booking=Booking.objects.get(pk=response.data['data']['id'])
        booking.status='expired';booking.save()
        restore_hourly_hold(booking)
        self.assertEqual(booking.hourly_stay.reservations.count(),3)
        self.assertEqual(set(booking.hourly_stay.reservations.values_list('physical_room__room_type_id',flat=True)),{self.room_type.pk,self.other.pk})

    def test_no_adults_children_required_and_ota_guest_fee_does_not_apply(self):
        self.hotel.ota_invoice_charges={'taxes':[], 'service_charges':[{'title':'Guest fee','mode':'fixed','value':'100','calculation_basis':'per_guest_per_night'}]}
        self.hotel.save()
        guests=[{'name':'A','phone':'09','is_primary':True},{'name':'B','phone':'08'}]
        selection=dict(self.selection,guests=guests)
        estimate=self.post('estimate/',selection)
        self.assertEqual(estimate.status_code,200,estimate.data)
        self.assertEqual(estimate.data['data']['grand_total'],90000)
        response=self.post('bookings/',dict(selection,**self.contact))
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(response.data['data']['grand_total'],90000)

    def test_public_nested_physical_selection_is_forbidden(self):
        import copy
        data=copy.deepcopy(self.selection)
        data['rooms'][0]['physical_room_ids']=[r.pk for r in self.rooms]
        response=self.client.post('/api/v1/public/hourly/bookings/',dict(data,**self.contact),format='json')
        self.assertEqual(response.status_code,400,response.data)
        self.assertFalse(Booking.objects.exists())

    def test_payment_checkin_checkout_apply_to_entire_booking(self):
        from unittest.mock import patch
        response=self.post('bookings/',dict(self.selection,**self.contact))
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(len(response.data['data']['invoices']),1)
        booking=Booking.objects.get(pk=response.data['data']['id'])
        paid=self.post(f'bookings/{booking.pk}/payments/',{'amount':'90000','provider':'cash'})
        self.assertEqual(paid.status_code,200,paid.data)
        booking.refresh_from_db()
        self.assertEqual(booking.status,'confirmed')
        self.assertEqual(booking.payments.count(),1)
        with patch('django.utils.timezone.now',return_value=self.start+timedelta(minutes=1)):
            checked=self.post(f'bookings/{booking.pk}/check-in/',{})
            self.assertEqual(checked.status_code,200,checked.data)
            self.assertEqual(PhysicalRoom.objects.filter(hotel=self.hotel,status='occupied').count(),3)
            checked=self.post(f'bookings/{booking.pk}/check-out/',{})
            self.assertEqual(checked.status_code,200,checked.data)
            self.assertEqual(PhysicalRoom.objects.filter(hotel=self.hotel,status='cleaning').count(),3)

    def test_public_core_business_id_resolves_hotel_for_estimate_and_create(self):
        selection = dict(self.selection, core_business_id=self.hotel.core_business_id)
        selection['start_at'] = self.start.astimezone(datetime_timezone.utc).isoformat()
        del selection['hotel_id']
        estimate = self.client.post('/api/v1/public/hourly/estimate/', selection, format='json')
        self.assertEqual(estimate.status_code, 200, estimate.data)
        self.assertEqual(estimate.data['data']['core_business_id'], self.hotel.core_business_id)
        expected = {'check_in_date': self.start.date().isoformat(),
                    'start_time': '09:00:00', 'end_time': '12:00:00'}
        for field, value in expected.items():
            self.assertEqual(estimate.data['data'][field], value)

        response = self.client.post('/api/v1/public/hourly/bookings/', dict(selection, **self.contact), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['core_business_id'], self.hotel.core_business_id)
        for field, value in expected.items():
            self.assertEqual(response.data['data'][field], value)

        self.assertEqual(Booking.objects.get(pk=response.data['data']['id']).hotel_id, self.hotel.pk)
        shared = self.client.get(f"/api/v1/public/bookings/{response.data['data']['public_token']}/")
        self.assertEqual(shared.status_code, 200, shared.data)
        self.assertEqual(shared.data['data']['rate_type'], 'hourly')
        self.assertEqual(shared.data['data']['duration_hours'], 3)
        for field, value in expected.items():
            self.assertEqual(shared.data['data'][field], value)


    def test_conflicting_business_and_hotel_ids_rejected(self):
        selection = dict(self.selection, core_business_id=self.hotel.core_business_id, hotel_id=self.hotel.pk + 999)
        response = self.client.post('/api/v1/public/hourly/estimate/', selection, format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def test_admin_business_scope_overrides_body_identifiers(self):
        selection = dict(self.selection, core_business_id=999999, hotel_id=999999)
        response = self.post('estimate/', selection)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['core_business_id'], self.hotel.core_business_id)

    def test_shared_invoice_config_does_not_apply_ota_or_pms_rules_to_hourly(self):
        from booking.services import create_invoice, _replace_invoice_lines
        response = self.post('bookings/', dict(self.selection, **self.contact))
        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(pk=response.data['data']['id'])
        for scope in (Invoice.ChargeScope.OTA, Invoice.ChargeScope.PMS):
            lines = [{'description': 'Manual service', 'quantity': 1, 'unit_price': 1000}]
            invoice = create_invoice(booking, Invoice.Type.EXTRA_SERVICE, lines,
                                     charge_scope=scope, apply_config=True)
            self.assertEqual(invoice.total, 1000)
            self.assertEqual(invoice.charge_snapshot, {'taxes': [], 'service_charges': []})
            _replace_invoice_lines(invoice, lines, apply_config=True)
            invoice.refresh_from_db()
            self.assertEqual(invoice.total, 1000)
            self.assertEqual(invoice.tax_total, 0)
