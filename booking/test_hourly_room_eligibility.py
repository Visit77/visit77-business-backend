from datetime import timedelta
from django.test import TestCase, override_settings
from django.utils import timezone
from booking.models import Booking, BookingRoom, RoomAssignment, HourlyRoom, PhysicalRoom, PhysicalRoomBlock


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyRoomEligibilityTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)
        HourlyRoom.objects.all().update(is_active=False)
        self.url=self.base+f'room-selection/?room_type_id={self.room_type.pk}&is_selected=false'

    def rows(self):
        response=self.client.get(self.url,**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        return {r['id']:r for r in response.data['data']}

    def reserve(self,status='confirmed',**changes):
        fields=dict(hotel=self.hotel,source='pms',inventory_mode='physical_room',reference='PMS-TEST',
            status=status,check_in=self.day,check_out=self.day+timedelta(days=1))
        fields.update(changes)
        booking=Booking.objects.create(**fields)
        booked=BookingRoom.objects.create(booking=booking,room_type=self.room_type,rate_plan=self.plan)
        assignment=RoomAssignment.objects.create(booking_room=booked,physical_room=self.rooms[0])
        return booking,assignment

    def test_vacant_unreserved_rooms_are_selectable_and_addable(self):
        row=self.rows()[self.rooms[0].pk]
        self.assertTrue(row['can_add_to_hourly'])
        self.assertIsNone(row['selection_block_reason'])
        response=self.client.put(self.url,{'selected_room_ids':[self.rooms[0].pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertTrue(HourlyRoom.objects.get(physical_room=self.rooms[0]).is_active)

    def test_occupied_cleaning_and_out_of_service_cannot_be_added(self):
        for status in ('occupied','cleaning','out_of_service'):
            PhysicalRoom.objects.filter(pk=self.rooms[0].pk).update(status=status)
            row=self.rows()[self.rooms[0].pk]
            self.assertFalse(row['can_add_to_hourly'])
            self.assertEqual(row['selection_block_reason'],status)
            response=self.client.post(self.base+'rooms/',{'physical_room_ids':[self.rooms[0].pk]},format='json',**self.headers)
            self.assertEqual(response.status_code,400,response.data)
        self.assertFalse(HourlyRoom.objects.get(physical_room=self.rooms[0]).is_active)

    def test_future_reservation_blocks_atomic_batch_and_cannot_bypass_via_post(self):
        booking,assignment=self.reserve()
        row=self.rows()[self.rooms[0].pk]
        self.assertEqual(row['selection_block_reason'],'active_reservation')
        response=self.client.put(self.url,{'selected_room_ids':[r.pk for r in self.rooms]},format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)
        self.assertFalse(HourlyRoom.objects.filter(is_active=True).exists())
        response=self.client.post(self.base+'rooms/',{'physical_room_ids':[self.rooms[0].pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)
        assignment.released_at=timezone.now();assignment.save(update_fields=['released_at'])
        self.assertTrue(self.rows()[self.rooms[0].pk]['can_add_to_hourly'])

    def test_overdue_checked_in_blocks_even_with_vacant_room_status(self):
        self.reserve(status='checked_in',check_in=timezone.localdate()-timedelta(days=3),check_out=timezone.localdate()-timedelta(days=2))
        self.assertEqual(self.rows()[self.rooms[0].pk]['selection_block_reason'],'active_reservation')

    def test_expired_pending_cancelled_and_checked_out_do_not_block(self):
        booking,_=self.reserve(status='pending_payment',hold_expires_at=timezone.now()-timedelta(seconds=1))
        self.assertTrue(self.rows()[self.rooms[0].pk]['can_add_to_hourly'])
        for status in ('cancelled','checked_out','expired'):
            Booking.objects.filter(pk=booking.pk).update(status=status)
            self.assertTrue(self.rows()[self.rooms[0].pk]['can_add_to_hourly'])
        Booking.objects.filter(pk=booking.pk).update(status='waiting_payment',hold_expires_at=timezone.now()+timedelta(minutes=5))
        self.assertFalse(self.rows()[self.rooms[0].pk]['can_add_to_hourly'])

    def test_room_block_and_revalidation_after_get(self):
        self.assertTrue(self.rows()[self.rooms[0].pk]['can_add_to_hourly'])
        PhysicalRoomBlock.objects.create(physical_room=self.rooms[0],start_date=self.day,end_date=self.day)
        self.assertEqual(self.rows()[self.rooms[0].pk]['selection_block_reason'],'active_room_block')
        response=self.client.put(self.url,{'selected_room_ids':[self.rooms[0].pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)

    def test_existing_hourly_selection_remains_idempotent(self):
        HourlyRoom.objects.filter(physical_room=self.rooms[0]).update(is_active=True)
        PhysicalRoom.objects.filter(pk=self.rooms[0].pk).update(status='occupied')
        response=self.client.get(self.base+'room-selection/',{'room_type_id':self.room_type.pk,'is_selected':True},**self.headers)
        row=response.data['data'][0]
        self.assertFalse(row['can_add_to_hourly'])
        self.assertEqual(row['selection_block_reason'],'already_selected')
        response=self.client.put(self.url,{'selected_room_ids':[self.rooms[0].pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
