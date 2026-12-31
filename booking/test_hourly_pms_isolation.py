from datetime import timedelta
from django.test import TestCase, override_settings
from booking.models import Booking, BookingRoom, HourlyRoom, PhysicalRoom, PhysicalRoomBlock


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyPMSIsolationTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)
        self.normal = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.room_type, room_number='PMS1')

    def test_pms_patch_is_rejected_but_normal_room_can_change(self):
        response = self.client.patch(f'/api/v1/admin/physical-rooms/{self.rooms[0].pk}/',
            {'status':'cleaning'},format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)
        self.rooms[0].refresh_from_db()
        self.assertEqual(self.rooms[0].status,'vacant')
        response = self.client.patch(f'/api/v1/admin/physical-rooms/{self.normal.pk}/',
            {'status':'cleaning'},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)

    def test_room_board_excludes_hourly_from_rows_floors_and_counts(self):
        response = self.client.get('/api/v1/admin/room-board/',{'date':str(self.day)},**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        data=response.data['data']
        self.assertEqual([r['id'] for r in data['rooms']],[self.normal.pk])
        self.assertEqual(data['summary']['total_rooms'],1)
        self.assertEqual(data['summary']['available'],1)
        self.assertEqual(sum(f['total_rooms'] for f in data['floors']),1)
        self.assertEqual([r['id'] for f in data['floors'] for r in f['rooms']],[self.normal.pk])
        detail=self.client.get(f'/api/v1/admin/physical-rooms/{self.rooms[0].pk}/',**self.headers)
        self.assertEqual(detail.status_code,200,detail.data)
        self.assertTrue(detail.data['data']['is_hourly'])
        HourlyRoom.objects.filter(physical_room=self.rooms[0]).update(is_active=False)
        response=self.client.get('/api/v1/admin/room-board/',**self.headers)
        self.assertEqual({r['id'] for r in response.data['data']['rooms']},{self.normal.pk,self.rooms[0].pk})

    def test_pms_search_excludes_hourly_even_without_any_booking(self):
        response = self.client.get('/api/v1/admin/available-rooms/search/',
            {'check_in':str(self.day),'check_out':str(self.day+timedelta(days=1)),
             'adults':1,'children':0,'guest_market':'local','workflow':'check_in'},**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        import json
        payload=json.dumps(response.data,default=str)
        self.assertIn('PMS1',payload)
        for room in self.rooms:
            self.assertNotIn(f'"physical_room_id": {room.pk},',payload)

    def test_pms_blocks_create_update_delete_and_unblock_are_rejected(self):
        block=PhysicalRoomBlock.objects.create(physical_room=self.rooms[0],start_date=self.day,end_date=self.day)
        url=f'/api/v1/admin/room-blocks/{block.pk}/'
        responses=[self.client.post('/api/v1/admin/room-blocks/',
            {'physical_room':self.rooms[0].pk,'start_date':str(self.day),'end_date':str(self.day)},format='json',**self.headers),
            self.client.patch(url,{'is_active':False},format='json',**self.headers),
            self.client.delete(url,**self.headers),
            self.client.post(url+'unblock/',{},format='json',**self.headers)]
        for response in responses:self.assertEqual(response.status_code,400,response.data)
        block.refresh_from_db()
        self.assertTrue(block.is_active)

    def test_assignment_and_walkin_services_reject_hourly_rooms(self):
        from booking.services import validate_assignment_preferences, _has_overlapping_room_assignment
        from rest_framework.exceptions import ValidationError
        with self.assertRaisesMessage(ValidationError,'Hourly PMS'):
            validate_assignment_preferences(None,self.rooms[0])
        with self.assertRaisesMessage(ValidationError,'Hourly PMS'):
            _has_overlapping_room_assignment(self.rooms[0],self.day,self.day+timedelta(days=1))
        validate_assignment_preferences(None,self.normal)

    def test_inactive_hourly_selection_is_accessible_to_pms_again(self):
        HourlyRoom.objects.filter(physical_room=self.rooms[0]).update(is_active=False)
        response=self.client.patch(f'/api/v1/admin/physical-rooms/{self.rooms[0].pk}/',
            {'note':'PMS room again'},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)

    def test_hourly_booking_rejected_by_pms_booking_guard(self):
        from booking.pms_room_access import require_pms_booking
        from rest_framework.exceptions import ValidationError
        booking=Booking.objects.create(hotel=self.hotel,source='hourly',reference='isolated',
            check_in=self.day,check_out=self.day+timedelta(days=1))
        with self.assertRaises(ValidationError):require_pms_booking(booking)

    def test_pms_api_cannot_assign_hourly_room_or_check_out_legacy_assignment(self):
        from booking.models import RoomAssignment
        booking=Booking.objects.create(hotel=self.hotel,source='pms',reference='ordinary',
            inventory_mode='physical_room',status='confirmed',
            check_in=self.day,check_out=self.day+timedelta(days=1))
        booked=BookingRoom.objects.create(booking=booking,room_type=self.room_type,rate_plan=self.plan)
        url=f'/api/v1/admin/bookings/{booking.pk}/'
        response=self.client.post(url+'assign-room/',{'booking_room_id':booked.pk,
            'physical_room_id':self.rooms[0].pk},format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)
        self.assertFalse(RoomAssignment.objects.filter(booking_room=booked).exists())
        RoomAssignment.objects.create(booking_room=booked,physical_room=self.rooms[0])
        Booking.objects.filter(pk=booking.pk).update(status='checked_in')
        response=self.client.post(url+'check-out/',{},format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)
        booking.refresh_from_db()
        self.assertEqual(booking.status,'checked_in')
        self.rooms[0].refresh_from_db()
        self.assertEqual(self.rooms[0].status,'vacant')
