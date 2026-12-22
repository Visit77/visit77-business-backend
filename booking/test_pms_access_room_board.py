from datetime import timedelta
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from booking.models import Booking, Hotel, PhysicalRoom, RoomAssignment
from booking.services import create_booking


@override_settings(BOOKING_ADMIN_API_KEY='test-admin-key')
class PMSAccessAndRoomBoardTests(TestCase):
    def setUp(self):
        from booking.tests import BookingServiceTests
        BookingServiceTests.setUp(self)
        self.client=APIClient()
        self.headers={'HTTP_X_BOOKING_ADMIN_KEY':'test-admin-key',
                      'HTTP_X_BOOKING_BUSINESS_ID':str(self.hotel.core_business_id)}

    def search(self):
        return self.client.get('/api/v1/admin/available-rooms/search/',
            {'check_in':str(self.check_in),'check_out':str(self.check_out),
             'adults':2,'children':0,'guest_market':'local','workflow':'check_in'},**self.headers)

    def test_active_pms_trial_allows_ota_hotel_to_search(self):
        self.hotel.package='ota'
        self.hotel.access_snapshot={'trial':{'is_active':True,'ends_at':(timezone.now()+timedelta(days=90)).isoformat()}}
        self.hotel.save()
        response=self.search()
        self.assertEqual(response.status_code,200,response.data)
        self.hotel.refresh_from_db()
        self.assertEqual(self.hotel.package,'ota')
        self.assertFalse(self.hotel.public_booking_enabled)

    def test_missing_inactive_expired_trial_do_not_grant_ota_search(self):
        self.hotel.package='ota'
        for trial in [{},{'is_active':False,'ends_at':(timezone.now()+timedelta(days=90)).isoformat()},
                      {'is_active':True,'ends_at':(timezone.now()-timedelta(seconds=1)).isoformat()}]:
            self.hotel.access_snapshot={'trial':trial}
            self.hotel.save()
            self.assertEqual(self.search().status_code,403)

    def make_reservation(self):
        from booking.tests import BookingServiceTests
        room=PhysicalRoom.objects.create(hotel=self.hotel,room_type=self.room_type,room_number='S201')
        payload=BookingServiceTests.payload(self)
        payload['source']='pms'
        payload['rooms'][0].update(quantity=1,adults=2,extra_beds=0)
        booking,_=create_booking(payload)
        booking.status=Booking.Status.CONFIRMED
        booking.save(update_fields=['status'])
        assignment=RoomAssignment.objects.create(physical_room=room,booking_room=booking.rooms.first())
        self.hotel.inventory_mode=Hotel.InventoryMode.ROOM_TYPE_COUNT
        self.hotel.save(update_fields=['inventory_mode'])
        return room,booking,assignment

    def board(self, room, day):
        response=self.client.get('/api/v1/admin/room-board/',{'date':str(day)},**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        return next(row for row in response.data['data']['rooms'] if row['id']==room.pk)

    def test_same_day_pms_assignment_shown_across_inventory_modes(self):
        room,booking,_=self.make_reservation()
        row=self.board(room,booking.check_in)
        self.assertEqual(str(row['booking_id']),str(booking.pk))
        self.assertIn(str(booking.pk),[str(item['booking_id']) for item in row['next_reservations']])

    def test_future_pms_assignment_shown_and_released_assignment_hidden(self):
        room,booking,assignment=self.make_reservation()
        day=booking.check_in-timedelta(days=1)
        self.assertIn(str(booking.pk),[str(item['booking_id']) for item in self.board(room,day)['next_reservations']])
        assignment.released_at=timezone.now()
        assignment.save(update_fields=['released_at'])
        self.assertEqual(self.board(room,day)['next_reservations'],[])
