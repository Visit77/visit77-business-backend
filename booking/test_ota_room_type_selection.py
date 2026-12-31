from datetime import timedelta
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from booking.models import Hotel, RoomType, PhysicalRoom, DailyInventory, Booking, BookingRoom, RoomAssignment


@override_settings(BOOKING_ADMIN_API_KEY='ota-key',BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class OTARoomTypeSelectionTests(TestCase):
    def setUp(self):
        from booking.tests import BookingServiceTests
        BookingServiceTests.setUp(self)
        self.client=APIClient()
        self.headers={'HTTP_X_BOOKING_ADMIN_KEY':'ota-key','HTTP_X_BOOKING_BUSINESS_ID':'77'}
        self.url=f'/api/v1/admin/ota-rooms/selection/?room_type_id={self.room_type.pk}'
        self.rooms=[PhysicalRoom.objects.create(hotel=self.hotel,room_type=self.room_type,
            room_number=f'R{i}',status=status,ota_enabled=False)
            for i,status in enumerate(['vacant','occupied','cleaning','out_of_service'])]

    def test_list_all_statuses_and_selected_filter(self):
        response=self.client.get(self.url,**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual({r['status'] for r in response.data['data']},{'vacant','occupied','cleaning','out_of_service'})
        self.assertTrue(all(r['can_add_to_ota'] for r in response.data['data']))
        PhysicalRoom.objects.filter(pk=self.rooms[0].pk).update(ota_enabled=True)
        response=self.client.get(self.url+'&is_selected=false',**self.headers)
        self.assertEqual(len(response.data['data']),3)
        response=self.client.get(self.url+'&is_selected=true',**self.headers)
        self.assertEqual([r['id'] for r in response.data['data']],[self.rooms[0].pk])
        self.assertEqual(self.client.get(self.url+'&is_selected=bad',**self.headers).status_code,400)

    def test_enroll_occupied_reserved_rooms_without_changing_operation_or_reservation(self):
        room=self.rooms[1]
        booking=Booking.objects.create(hotel=self.hotel,reference='PMS-RES',source='pms',status='confirmed',
            check_in=self.check_in,check_out=self.check_out)
        booked=BookingRoom.objects.create(booking=booking,room_type=self.room_type,rate_plan=self.rate_plan)
        assignment=RoomAssignment.objects.create(booking_room=booked,physical_room=room)
        DailyInventory.objects.update_or_create(room_type=self.room_type,stay_date=self.check_in,
            defaults={'total_rooms':4,'reserved_rooms':3})
        response=self.client.put(self.url,{'selected_room_ids':[room.pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        room.refresh_from_db();self.assertTrue(room.ota_enabled);self.assertEqual(room.status,'occupied')
        assignment.refresh_from_db();self.assertIsNone(assignment.released_at)
        self.assertTrue(next(r for r in response.data['data'] if r['id']==room.pk)['is_selected'])

    def test_wrong_type_business_inactive_and_invalid_scope_are_rejected(self):
        other_type=RoomType.objects.create(hotel=self.hotel,core_room_type_id=999,name='Other')
        other_room=PhysicalRoom.objects.create(hotel=self.hotel,room_type=other_type,room_number='Other',ota_enabled=False)
        response=self.client.put(self.url,{'selected_room_ids':[self.rooms[0].pk,other_room.pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)
        self.assertFalse(PhysicalRoom.objects.get(pk=self.rooms[0].pk).ota_enabled)
        for value,code in [('bad',400),('999999',404)]:
            self.assertEqual(self.client.get('/api/v1/admin/ota-rooms/selection/',{'room_type_id':value},**self.headers).status_code,code)
        other=Hotel.objects.create(core_business_id=99,name='Other')
        self.assertEqual(self.client.get(self.url,HTTP_X_BOOKING_ADMIN_KEY='ota-key',HTTP_X_BOOKING_BUSINESS_ID='99').status_code,404)
        PhysicalRoom.objects.filter(pk=self.rooms[0].pk).update(is_active=False)
        response=self.client.get(self.url,**self.headers)
        self.assertNotIn(self.rooms[0].pk,[r['id'] for r in response.data['data']])
        self.assertEqual(self.client.put(self.url,{'selected_room_ids':[self.rooms[0].pk]},format='json',**self.headers).status_code,400)

    def test_deselect_keeps_commitment_protection_and_legacy_response(self):
        booking=Booking.objects.create(hotel=self.hotel,reference='OTA-COMMITTED',source='ota',
            inventory_mode='physical_room',status='confirmed',check_in=self.check_in,check_out=self.check_out)
        BookingRoom.objects.create(booking=booking,room_type=self.room_type,rate_plan=self.rate_plan)
        room=self.rooms[0]
        PhysicalRoom.objects.filter(pk=room.pk).update(ota_enabled=True)
        DailyInventory.objects.update_or_create(room_type=self.room_type,stay_date=self.check_in,
            defaults={'total_rooms':1,'reserved_rooms':1})
        response=self.client.put(self.url,{'deselected_room_ids':[room.pk]},format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)
        room.refresh_from_db();self.assertTrue(room.ota_enabled)
        response=self.client.get('/api/v1/admin/ota-rooms/selection/',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertIn('room_types',response.data['data'])

    def test_count_mode_is_not_silently_changed(self):
        self.hotel.inventory_mode='room_type_count';self.hotel.save(update_fields=['inventory_mode'])
        self.assertEqual(self.client.get(self.url,**self.headers).status_code,400)
        self.assertEqual(self.client.put(self.url,{'selected_room_ids':[self.rooms[0].pk]},format='json',**self.headers).status_code,400)

    def test_selection_aliases_omit_room_view_standard_and_beds(self):
        self.room_type.room_price_setup = True
        self.room_type.save(update_fields=['room_price_setup'])
        room = self.rooms[0]
        room.core_snapshot = {'room_view': 'City', 'room_standard': {'id': 1},
            'beds': [{'bed_type': 'King'}]}
        room.save(update_fields=['core_snapshot'])
        for endpoint in ('selection/', 'room-selection/'):
            for params in ({'include_unselected': True}, {'room_type_id': self.room_type.pk}):
                response = self.client.get('/api/v1/admin/ota-rooms/' + endpoint,
                    params, **self.headers)
                self.assertEqual(response.status_code, 200, response.data)
                data = response.data['data']
                rows = data if isinstance(data, list) else [r for t in data['room_types'] for r in t['rooms']]
                self.assertTrue(rows)
                for row in rows:
                    for field in ('room_view', 'room_views', 'room_standard', 'room_standard_id', 'beds', 'bed_type', 'bed_types'):
                        self.assertNotIn(field, row)

    def test_pms_booking_does_not_prevent_deselecting_ota_room(self):
        room = self.rooms[1]
        PhysicalRoom.objects.filter(pk=room.pk).update(ota_enabled=True)
        booking = Booking.objects.create(hotel=self.hotel, reference='PMS-ONLY', source='pms',
            inventory_mode='physical_room', status='checked_in', check_in=self.check_in, check_out=self.check_out)
        booked = BookingRoom.objects.create(booking=booking, room_type=self.room_type, rate_plan=self.rate_plan)
        assignment = RoomAssignment.objects.create(booking_room=booked, physical_room=room)
        DailyInventory.objects.update_or_create(room_type=self.room_type, stay_date=self.check_in,
            defaults={'total_rooms': 4, 'reserved_rooms': 1, 'held_rooms': 2})
        response = self.client.put(self.url, {'deselected_room_ids': [room.pk]}, format='json', **self.headers)
        self.assertEqual(response.status_code, 200, response.data)
        room.refresh_from_db(); booking.refresh_from_db(); assignment.refresh_from_db()
        self.assertFalse(room.ota_enabled)
        self.assertEqual(room.status, 'occupied')
        self.assertEqual(booking.status, 'checked_in')
        self.assertIsNone(assignment.released_at)

    def test_live_ota_hold_blocks_removal_without_daily_inventory_row(self):
        room = self.rooms[0]
        PhysicalRoom.objects.filter(pk=room.pk).update(ota_enabled=True)
        booking = Booking.objects.create(hotel=self.hotel, reference='OTA-HOLD', source='ota',
            inventory_mode='physical_room', status='pending_payment', check_in=self.check_in, check_out=self.check_out,
            hold_expires_at=timezone.now()+timedelta(minutes=10))
        BookingRoom.objects.create(booking=booking, room_type=self.room_type, rate_plan=self.rate_plan, quantity=2)
        DailyInventory.objects.filter(room_type=self.room_type).delete()
        payload = {'deselected_room_ids': [room.pk]}
        response = self.client.put(self.url, payload, format='json', **self.headers)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['data']['conflict_dates'][0]['committed_rooms'], '2')
        room.refresh_from_db(); self.assertTrue(room.ota_enabled)
        booking.hold_expires_at=timezone.now()-timedelta(minutes=1)
        booking.save(update_fields=['hold_expires_at'])
        response = self.client.put(self.url, payload, format='json', **self.headers)
        self.assertEqual(response.status_code, 200, response.data)
        room.refresh_from_db(); self.assertFalse(room.ota_enabled)
