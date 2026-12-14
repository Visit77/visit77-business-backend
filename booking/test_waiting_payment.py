from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from booking.models import Booking, BookingRoom, DailyInventory, Hotel, RatePlan, RoomType
from booking.services import (ensure_daily_inventory_for_room_type, ensure_initial_invoice,
    expire_pending_bookings, cancel_booking, reconcile_daily_inventory_for_room_type)


@override_settings(BOOKING_ADMIN_API_KEY='key')
class WaitingPaymentTests(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(core_business_id=77, name='Hotel', package='ota_pms', inventory_mode='room_type_count')
        self.room = RoomType.objects.create(hotel=self.hotel, core_room_type_id=1, name='Room',
            room_type_count_inventory=5, room_price_setup=True, local_mmk_price=100)
        self.plan = RatePlan.objects.create(room_type=self.room, code='local', name='Local', base_price=100)
        start = timezone.localdate() + timedelta(days=2)
        self.booking = Booking.objects.create(hotel=self.hotel, reference='WAIT-TEST', source='ota',
            inventory_mode='room_type_count', check_in=start, check_out=start+timedelta(days=1),
            room_total=100, grand_total=100, currency='MMK', contact_name='Guest', contact_phone='09',
            hold_expires_at=timezone.now()+timedelta(minutes=15))
        BookingRoom.objects.create(booking=self.booking, room_type=self.room, rate_plan=self.plan, quantity=1, total=100)
        ensure_daily_inventory_for_room_type(self.room, start, days=1)
        reconcile_daily_inventory_for_room_type(self.room, start, start+timedelta(days=1))
        ensure_initial_invoice(self.booking)
        self.client=APIClient()
        self.url=f'/api/v1/public/bookings/{self.booking.public_token}/aya-payment/'

    @patch('booking.views.CoreClient.post', return_value={'checkout_url': 'https://checkout.example'})
    def test_checkout_retry_then_webhook_confirms_and_moves_hold_once(self, core):
        for _ in range(2):
            response=self.client.post(self.url, {}, format='json')
            self.assertEqual(response.status_code,200,response.data)
            self.assertEqual(response.data['data']['booking']['status'],'waiting_payment')
        self.booking.refresh_from_db()
        reconcile_daily_inventory_for_room_type(self.room,self.booking.check_in,self.booking.check_out)
        self.assertEqual(DailyInventory.objects.get(room_type=self.room, stay_date=self.booking.check_in).held_rooms,1)
        payload={'booking_id':str(self.booking.pk),'business_id':77,
            'payment':{'amount':'100','currency':'MMK','payment_reference':'WAIT-001','provider':'aya','status':'success'},
            'aya':{'status_code':'00'}}
        response=self.client.post('/api/v1/admin/payments/core-success/',payload,format='json',HTTP_X_BOOKING_ADMIN_KEY='key')
        self.assertEqual(response.status_code,201,response.data)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status,'confirmed')
        self.assertIsNone(self.booking.hold_expires_at)
        inventory=DailyInventory.objects.get(room_type=self.room, stay_date=self.booking.check_in)
        self.assertEqual((inventory.held_rooms,inventory.reserved_rooms),(0,1))
        response=self.client.post('/api/v1/admin/payments/core-success/',payload,format='json',HTTP_X_BOOKING_ADMIN_KEY='key')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(self.client.post(self.url,{},format='json').status_code,400)

    def test_waiting_expiry_releases_held_inventory(self):
        Booking.objects.filter(pk=self.booking.pk).update(status='waiting_payment',hold_expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(expire_pending_bookings(),1)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status,'expired')
        self.assertEqual(DailyInventory.objects.get(room_type=self.room, stay_date=self.booking.check_in).held_rooms,0)

    def test_waiting_cancel_releases_held_not_reserved_inventory(self):
        Booking.objects.filter(pk=self.booking.pk).update(status='waiting_payment')
        canceled=cancel_booking(self.booking)
        self.assertEqual(canceled.status,'canceled')
        self.assertEqual(DailyInventory.objects.get(room_type=self.room, stay_date=self.booking.check_in).held_rooms,0)
