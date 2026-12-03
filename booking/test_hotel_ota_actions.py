from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from booking.models import (Booking, BookingRoom, DailyInventory, Hotel, RatePlan, RoomType,
                            PhysicalRoom, RoomAssignment, HotelOTABookingAction)
from booking.services import ensure_daily_inventory_for_room_type, reconcile_daily_inventory_for_room_type, availability_for_hotel
from booking.hotel_ota_actions import update_hotel_ota_status


@override_settings(BOOKING_ADMIN_API_KEY='key')
class HotelOTAActionTests(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(core_business_id=77, name='Hotel', package='ota_pms', inventory_mode='room_type_count')
        self.room = RoomType.objects.create(hotel=self.hotel, core_room_type_id=301, name='Double',
            room_price_setup=True, local_mmk_price=1000, room_type_count_inventory=5)
        self.plan = RatePlan.objects.create(room_type=self.room, code='local', name='Local',
            guest_market='local', base_price=1000, default_price=1000)
        self.start = timezone.localdate() + timedelta(days=2)
        self.end = self.start + timedelta(days=2)
        self.booking = Booking.objects.create(hotel=self.hotel, reference='OTA', source='ota',
            status='confirmed', inventory_mode='room_type_count', check_in=self.start, check_out=self.end,
            contact_name='Guest', contact_phone='0912345', grand_total=2000)
        BookingRoom.objects.create(booking=self.booking, room_type=self.room, rate_plan=self.plan, quantity=1, total=2000)
        ensure_daily_inventory_for_room_type(self.room, self.start, days=2)
        reconcile_daily_inventory_for_room_type(self.room, self.start, self.end)
        self.client = APIClient()
        self.client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='77')
        self.url = f'/api/v1/admin/bookings/{self.booking.pk}/hotel-ota-status/'

    def test_no_show_keeps_inventory_when_false_then_releases_once_by_default(self):
        response = self.client.patch(self.url, {'status': 'no_show', 'release_inventory': False, 'note': 'Guest did not arrive'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['rooms'][0]['nights'], 2)
        self.assertIsInstance(response.data['data']['rooms'][0]['nights'], int)
        self.assertEqual(response.data['data']['rooms'][0]['room_type_id'], self.room.pk)
        self.assertIsInstance(response.data['data']['rooms'][0]['room_type_id'], int)
        self.booking.refresh_from_db()
        self.assertFalse(self.booking.hotel_ota_inventory_released)
        self.assertEqual(DailyInventory.objects.get(room_type=self.room, stay_date=self.start).reserved_rooms, 1)
        response = self.client.patch(self.url, {'status': 'no_show', 'note': 'Room reopened'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.Status.CONFIRMED)
        self.assertFalse(self.booking.is_no_show)
        self.assertTrue(self.booking.hotel_ota_inventory_released)
        self.assertEqual(self.booking.grand_total, Decimal('2000'))
        self.assertFalse(self.booking.payments.exists())
        reconcile_daily_inventory_for_room_type(self.room, self.start, self.end)
        self.assertEqual(DailyInventory.objects.get(room_type=self.room, stay_date=self.start).reserved_rooms, 0)
        self.assertEqual(self.client.patch(self.url, {'status': 'no_show'}, format='json').status_code, 200)
        self.assertEqual(DailyInventory.objects.get(room_type=self.room, stay_date=self.start).reserved_rooms, 0)
        self.assertEqual(availability_for_hotel(self.hotel, self.start, self.end)[0]['available_rooms'], 5)
        self.assertEqual(self.client.get(self.url).data['data']['history'][0]['status'], 'no_show')

    def test_cancel_and_refund_force_release_without_money_or_status_changes(self):
        for status in ('cancel', 'refund'):
            response = self.client.post(self.url, {'status': status, 'release_inventory': False, 'note': 'Hotel request'}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.booking.refresh_from_db()
            self.assertTrue(self.booking.hotel_ota_inventory_released)
            self.assertEqual(self.booking.status, 'confirmed')
            self.assertEqual(self.booking.grand_total, 2000)
            self.assertEqual(self.booking.hotel_ota_remittance_note, status.title())
            self.assertFalse(self.booking.payments.exists())
        rows = self.client.get('/api/v1/admin/ota-records/').data['data']['rooms']
        self.assertEqual(rows[0]['hotel_ota_status'], 'refund')
        self.assertEqual(rows[0]['booking_status'], 'confirmed')

    def test_business_scope_pms_and_invalid_inputs(self):
        self.client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='88')
        self.assertEqual(self.client.patch(self.url, {'status': 'cancel'}, format='json').status_code, 404)
        self.client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='77')
        for data in ({'status': 'unknown'}, {'status': 'no_show', 'release_inventory': 'false'},
                     {'status': 'cancel', 'note': ['bad']}):
            self.assertEqual(self.client.patch(self.url, data, format='json').status_code, 400)
        self.booking.source = Booking.Source.PMS
        self.booking.inventory_mode = Hotel.InventoryMode.PHYSICAL_ROOM
        self.booking.save(update_fields=['source', 'inventory_mode'])
        self.assertEqual(self.client.patch(self.url, {'status': 'cancel'}, format='json').status_code, 400)
        self.assertFalse(HotelOTABookingAction.objects.exists())

    def test_physical_assignment_is_released_and_other_booking_stays_reserved(self):
        self.hotel.inventory_mode = Hotel.InventoryMode.PHYSICAL_ROOM
        self.hotel.save(update_fields=['inventory_mode'])
        self.booking.inventory_mode = self.hotel.inventory_mode
        self.booking.status = Booking.Status.CHECKED_IN
        self.booking.save(update_fields=['inventory_mode', 'status'])
        physical = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room, core_physical_room_id=501,
            room_number='501', ota_enabled=True, ota_sale_open=True, status=PhysicalRoom.Status.OCCUPIED)
        assignment = RoomAssignment.objects.create(booking_room=self.booking.rooms.get(), physical_room=physical)
        self.booking.status = Booking.Status.CONFIRMED
        self.booking.save(update_fields=['status'])
        update_hotel_ota_status(self.booking, status='no_show', release_inventory=False)
        from booking.services import auto_cancel_no_show_reservations
        self.assertEqual(auto_cancel_no_show_reservations(as_of=self.end + timedelta(days=1)), 0)
        result = update_hotel_ota_status(self.booking, status='cancel')
        assignment.refresh_from_db()
        physical.refresh_from_db()
        self.assertIsNotNone(assignment.released_at)
        self.assertEqual(physical.status, PhysicalRoom.Status.VACANT)
        self.assertEqual(result.status, Booking.Status.CONFIRMED)

    def test_remittance_api_note_and_pdf_do_not_change_payout(self):
        from pathlib import Path
        from booking.models import Payment, OTARemittance, OTARemittanceItem, OTARevenueLedger
        from booking.remittance_views import _remittance_item_data, _ledger_item_data
        from booking.booking_services.remittance_pdf import render_remittance_statement_pdf
        payment = Payment.objects.create(booking=self.booking, provider='aya', status='paid',
            amount=2000, currency='MMK', invoice_number='TEST-INV')
        ledger = OTARevenueLedger.objects.create(hotel=self.hotel, booking=self.booking, payment=payment,
            event_key='test-collection', event_type='booking_collection', gross_amount=2000, effective_at=timezone.now())
        statement = OTARemittance.objects.create(hotel=self.hotel, period_from=self.start, period_to=self.end,
            gross_booking_amount=2000, net_remittance_amount=1900)
        item = OTARemittanceItem.objects.create(remittance=statement, ledger_entry=ledger, booking=self.booking,
            item_type='booking_collection', gross_amount=2000)
        update_hotel_ota_status(self.booking, status='refund', note='Hotel marked refund; payment handled separately.')
        self.booking.refresh_from_db()
        item.booking = self.booking
        ledger.booking = self.booking
        self.assertEqual(_remittance_item_data(statement, item)['note'], 'Refund')
        self.assertEqual(_ledger_item_data(self.hotel, ledger)['hotel_ota_status'], 'refund')
        statement.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(statement.net_remittance_amount, Decimal('1900'))
        self.assertEqual(payment.refunded_amount, 0)
        self.assertEqual(payment.status, 'paid')
        pdf = render_remittance_statement_pdf(statement)
        self.assertTrue(pdf.startswith(b'%PDF'))
        Path('/tmp/hotel-ota-remittance-preview.pdf').write_bytes(pdf)

    def test_release_does_not_free_other_bookings_inventory(self):
        other = Booking.objects.create(hotel=self.hotel, reference='OTHER', source='ota',
            status='confirmed', inventory_mode='room_type_count', check_in=self.start, check_out=self.end,
            contact_name='Other', contact_phone='0912345', grand_total=4000)
        BookingRoom.objects.create(booking=other, room_type=self.room, rate_plan=self.plan, quantity=2, total=4000)
        reconcile_daily_inventory_for_room_type(self.room, self.start, self.end)
        self.assertEqual(DailyInventory.objects.get(room_type=self.room, stay_date=self.start).reserved_rooms, 3)
        update_hotel_ota_status(self.booking, status='cancel')
        self.assertEqual(DailyInventory.objects.get(room_type=self.room, stay_date=self.start).reserved_rooms, 2)
        self.assertEqual(availability_for_hotel(self.hotel, self.start, self.end)[0]['available_rooms'], 3)


    def test_booking_detail_returns_integer_room_nights_and_hotel_date_status(self):
        from unittest.mock import patch
        from datetime import datetime, timezone as dt_timezone
        self.hotel.timezone = "Asia/Yangon"
        self.hotel.save(update_fields=["timezone"])
        detail_url = f'/api/v1/admin/bookings/{self.booking.pk}/'
        # UTC previous day is already check-in day in the hotel's timezone.
        for local_day, expected in ((self.start - timedelta(days=1), "upcoming"),
                                    (self.start, "active"), (self.end, "past")):
            instant = datetime.combine(local_day - timedelta(days=1), datetime.min.time(),
                                       tzinfo=dt_timezone.utc) + timedelta(hours=18)
            with patch("django.utils.timezone.now", return_value=instant):
                response = self.client.get(detail_url)
            self.assertEqual(response.status_code, 200, response.data)
            data = response.data['data']
            self.assertEqual(data['check_in_date_status'], expected)
            self.assertEqual(data['nights'], 2)
            self.assertEqual(data['rooms'][0]['nights'], 2)
            self.assertIsInstance(data['rooms'][0]['nights'], int)


    def test_detail_survives_inventory_mode_change_but_enforces_business_scope(self):
        self.hotel.inventory_mode = Hotel.InventoryMode.PHYSICAL_ROOM
        self.hotel.save(update_fields=['inventory_mode'])
        url = f'/api/v1/admin/bookings/{self.booking.pk}/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(str(response.data['data']['id']), str(self.booking.pk))
        self.client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='88')
        self.assertEqual(self.client.get(url).status_code, 404)


    def test_ota_records_search_code_suffix_room_and_guest_contacts_before_pagination(self):
        from booking.models import Guest
        self.booking.booking_code = 'V77-HTL-26-123456'
        self.booking.contact_name = 'Contact Person'
        self.booking.contact_phone = '09987654321'
        self.booking.contact_email = 'contact@example.com'
        self.booking.save(update_fields=['booking_code', 'contact_name', 'contact_phone', 'contact_email'])
        for name in ('Alice Guest', 'Alice Second'):
            Guest.objects.create(booking=self.booking, name=name, phone='09123456789', email='alice@example.com')
        other = Booking.objects.create(hotel=self.hotel, reference='UNRELATED', source='ota',
            status='confirmed', inventory_mode='room_type_count', check_in=self.start, check_out=self.end,
            contact_name='Bob', contact_phone='0900000')
        room = RoomType.objects.create(hotel=self.hotel, core_room_type_id=302, name='Single')
        BookingRoom.objects.create(booking=other, room_type=room, rate_plan=self.plan, quantity=1)
        url = '/api/v1/admin/ota-records/'
        for search in ('123456', 'V77-HTL-26-123456', 'double', ' alice ', '09123456789',
                       'ALICE@EXAMPLE.COM', 'Contact Person', '09987654321', 'contact@example.com'):
            with self.subTest(search=search):
                response = self.client.get(url, {'search': search, 'limit': 1, 'offset': 1})
                self.assertEqual(response.status_code, 200, response.data)
                data = response.data['data']
                self.assertEqual(data['count'], 1)
                self.assertEqual(str(data['rooms'][0]['booking_id']), str(self.booking.pk))
        self.assertEqual(self.client.get(url, {'search': 'nothingmatches'}).data['data']['count'], 0)
        self.assertEqual(self.client.get(url, {'search': '  '}).data['data']['count'], 2)

    def test_room_views_from_core_view_options_in_records_and_detail(self):
        views = [{'id': 5, 'name': 'Sea View'}, {'id': 6, 'name': 'City View'}]
        self.room.core_snapshot = {'view_options': [{'room_view': view} for view in views]}
        self.room.save(update_fields=['core_snapshot'])
        records = self.client.get('/api/v1/admin/ota-records/').data['data']['rooms']
        self.assertEqual(records[0]['room_views'], views)
        response = self.client.get(f'/api/v1/admin/bookings/{self.booking.pk}/')
        self.assertEqual(response.status_code, 200, response.data)
        room = response.data['data']['rooms'][0]
        self.assertEqual(room['room_views'], views)
        self.assertEqual(room['room_type']['room_views'], views)


    def test_bed_type_falls_back_to_multi_bed_snapshot_in_records_and_detail(self):
        bed_type = {'id': 8, 'name': 'King Bed'}
        beds = [{'id': 99, 'bed_type': bed_type, 'quantity': 1}]
        self.room.core_snapshot = {'bed_type': None, 'beds': beds}
        self.room.save(update_fields=['core_snapshot'])
        records = self.client.get('/api/v1/admin/ota-records/').data['data']['rooms']
        self.assertEqual(records[0]['bed_type'], bed_type)
        detail = self.client.get(f'/api/v1/admin/bookings/{self.booking.pk}/').data['data']['rooms'][0]
        self.assertEqual(detail['bed_type'], bed_type)
        self.assertEqual(detail['beds'], beds)
        self.assertEqual(detail['room_type']['bed_type'], bed_type)

    def test_ota_guest_records_search_order_pagination_and_contact_fallback(self):
        from booking.models import Guest
        Guest.objects.create(booking=self.booking, name='Alice', phone='09123456', email='alice@example.com')
        Guest.objects.create(booking=self.booking, name='Bob', phone='09987654', email='bob@example.com')
        # Multiple rooms must not duplicate the booking's guests.
        BookingRoom.objects.create(booking=self.booking, room_type=self.room, rate_plan=self.plan, quantity=1)
        url = '/api/v1/admin/ota-guest-records/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual(data['count'], 2)
        self.assertEqual(data['guests'][0]['check_in_date_status'], 'upcoming')
        self.assertEqual(len(data['guests'][0]['rooms']), 2)
        for search in (' alice ', '09123456', 'ALICE@EXAMPLE.COM'):
            result = self.client.get(url, {'search': search}).data['data']
            self.assertEqual(result['count'], 1)
            self.assertEqual(result['guests'][0]['guest']['name'], 'Alice')
        self.booking.refresh_from_db()
        code = self.booking.booking_code
        result = self.client.get(url, {'search': code[-6:], 'limit': 1, 'offset': 2}).data['data']
        self.assertEqual(result['count'], 2)
        self.assertEqual(result['returned_count'], 1)
        self.assertEqual(result['guests'][0]['guest']['name'], 'Bob')
        self.assertFalse(result['has_next'])
        self.assertEqual(self.client.get(url, {'offset': 0}).status_code, 400)
        self.booking.guests.all().delete()
        result = self.client.get(url).data['data']
        self.assertEqual(result['count'], 1)
        self.assertIsNone(result['guests'][0]['guest_id'])
        self.assertEqual(result['guests'][0]['guest']['name'], self.booking.contact_name)
        self.client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='88')
        self.assertNotEqual(self.client.get(url).status_code, 200)


    def test_ota_records_and_guests_keep_confirmed_history_after_mode_change(self):
        self.hotel.inventory_mode = Hotel.InventoryMode.PHYSICAL_ROOM
        self.hotel.save(update_fields=['inventory_mode'])
        for path, key in (('/api/v1/admin/ota-records/', 'rooms'),
                          ('/api/v1/admin/ota-guest-records/', 'guests')):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data']['count'], 1)
            self.assertEqual(response.data['data'][key][0]['booking_id'], str(self.booking.pk))
        self.booking.status = Booking.Status.CANCELED
        self.booking.save(update_fields=['status'])
        self.assertEqual(self.client.get('/api/v1/admin/ota-records/').data['data']['count'], 0)
