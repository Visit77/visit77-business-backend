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
        self.assertEqual(str(row['booking_id']),str(self.booking.pk))
        self.assertIn(str(self.booking.pk),[str(item['booking_id']) for item in row['next_reservations']])

    def test_future_pms_reservation_is_visible_and_released_assignment_is_not(self):
        day=self.booking.check_in-timedelta(days=1)
        row=self.room_on(day)
        self.assertIn(str(self.booking.pk),[str(item['booking_id']) for item in row['next_reservations']])
        from django.utils import timezone
        self.assignment.released_at=timezone.now()
        self.assignment.save(update_fields=['released_at'])
        self.assertEqual(self.room_on(day)['next_reservations'],[])
