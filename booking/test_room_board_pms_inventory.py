from datetime import timedelta
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from booking.models import Booking, Hotel, PhysicalRoom, RoomAssignment
from booking.services import create_booking


@override_settings(BOOKING_ADMIN_API_KEY='test-admin-key')
class RoomBoardPMSInventoryTests(TestCase):
    def setUp(self):
        from booking.tests import BookingServiceTests
        BookingServiceTests.setUp(self)
        self.client=APIClient()
        self.room=PhysicalRoom.objects.create(hotel=self.hotel,room_type=self.room_type,room_number='S201')
        payload=BookingServiceTests.payload(self)
        payload['source']='pms'
        payload['rooms'][0].update(quantity=1, adults=2, extra_beds=0)
        self.booking,_=create_booking(payload)
        self.booking.status=Booking.Status.CONFIRMED
        self.booking.save(update_fields=['status'])
        self.assignment=RoomAssignment.objects.create(physical_room=self.room,booking_room=self.booking.rooms.first())
        self.hotel.inventory_mode=Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=['inventory_mode'])
        self.headers={'HTTP_X_BOOKING_ADMIN_KEY':'test-admin-key','HTTP_X_BOOKING_BUSINESS_ID':str(self.hotel.core_business_id)}

    def room_on(self, day):
        response=self.client.get('/api/v1/admin/room-board/',{'date':str(day)},**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        return next(row for row in response.data['data']['rooms'] if row['id']==self.room.pk)

    def test_same_day_pms_reservation_is_visible_with_different_hotel_mode(self):
        row=self.room_on(self.booking.check_in)
        self.assertEqual(str(row['assignment']['booking_id']),str(self.booking.pk))
        self.assertIn(str(self.booking.pk),[str(item['booking_id']) for item in row['next_reservations']])

    def test_future_pms_reservation_is_visible_and_released_assignment_is_not(self):
        day=self.booking.check_in-timedelta(days=1)
        row=self.room_on(day)
        self.assertIn(str(self.booking.pk),[str(item['booking_id']) for item in row['next_reservations']])
        from django.utils import timezone
        self.assignment.released_at=timezone.now()
        self.assignment.save(update_fields=['released_at'])
        self.assertEqual(self.room_on(day)['next_reservations'],[])

    def assert_detail_matches_board(self, day):
        expected=self.room_on(day)
        response=self.client.get(f'/api/v1/admin/physical-rooms/{self.room.pk}/',{'date':str(day)},**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        actual=response.data['data']
        for key,value in expected.items():
            if key=='current_booking' and value is not None:
                self.assertIn('invoices',actual[key])
                for name,field in value.items():self.assertEqual(actual[key][name],field,name)
            elif key=='room_type':
                for name,field in value.items():self.assertEqual(actual[key][name],field,name)
            else:self.assertEqual(actual[key],value,key)
        return actual

    def test_detail_matches_board_for_current_and_future_reservations(self):
        current=self.assert_detail_matches_board(self.booking.check_in)
        self.assertEqual(str(current['booking_id']),str(self.booking.pk))
        self.assertIsNotNone(current['assignment'])
        self.assertEqual(current['operational_status'],self.room.status)
        future=self.assert_detail_matches_board(self.booking.check_in-timedelta(days=1))
        self.assertIsNone(future['current_booking'])
        self.assertTrue(future['next_reservations'])
        self.assertIn('timeline_text',future)

    def test_detail_matches_board_for_overdue_checked_in_and_blocks(self):
        from booking.models import PhysicalRoomBlock
        Booking.objects.filter(pk=self.booking.pk).update(status='checked_in')
        row=self.assert_detail_matches_board(self.booking.check_out+timedelta(days=2))
        self.assertEqual(row['display_status'],'occupied')
        self.assertEqual(str(row['booking_id']),str(self.booking.pk))
        self.assignment.released_at=self.booking.created_at
        self.assignment.save(update_fields=['released_at'])
        PhysicalRoomBlock.objects.create(physical_room=self.room,start_date=self.booking.check_in,end_date=self.booking.check_out)
        row=self.assert_detail_matches_board(self.booking.check_in)
        self.assertEqual(row['display_status'],'blocked')
        self.assertIsNotNone(row['block'])
        self.assertIsNone(row['current_booking'])

    def test_detail_scoping_and_inactive_room_remain_supported(self):
        from booking.models import Hotel
        other=Hotel.objects.create(core_business_id=91234567,name='Other business')
        headers=dict(self.headers,HTTP_X_BOOKING_BUSINESS_ID=str(other.core_business_id))
        url=f'/api/v1/admin/physical-rooms/{self.room.pk}/'
        self.assertEqual(self.client.get(url,**headers).status_code,404)
        self.assertEqual(self.client.get(url,{'date':'invalid'},**self.headers).status_code,400)
        self.assertEqual(self.client.get(url,{'core_business_id':other.core_business_id},**self.headers).status_code,400)
        PhysicalRoom.objects.filter(pk=self.room.pk).update(is_active=False)
        response=self.client.get(url,{'date':str(self.booking.check_in)},**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertFalse(response.data['data']['is_active'])
        self.assertIn('timeline',response.data['data'])
