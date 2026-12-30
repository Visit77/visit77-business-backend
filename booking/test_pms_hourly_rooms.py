from django.test import TestCase, override_settings
from booking.models import Hotel, RoomType, PhysicalRoom, HourlyRoom


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key',BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class PMSHourlyRoomsTests(TestCase):
    url='/api/v1/admin/room-board/hourly-rooms/'

    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)
        self.normal=PhysicalRoom.objects.create(hotel=self.hotel,room_type=self.room_type,room_number='PMS1')

    def test_selected_hourly_rooms_are_visible_readonly_and_not_in_pms_board(self):
        PhysicalRoom.objects.filter(pk=self.rooms[0].pk).update(status='occupied')
        response=self.client.get(self.url,**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        data=response.data['data']
        self.assertEqual(data['title'],'Hourly Room')
        self.assertEqual(data['total_rooms'],2)
        self.assertTrue(data['is_read_only'])
        self.assertEqual({r['id'] for r in data['rooms']},{r.pk for r in self.rooms})
        for row in data['rooms']:
            self.assertTrue(row['is_hourly']);self.assertTrue(row['is_read_only'])
            self.assertFalse(row['pms_actions_allowed'])
            self.assertNotIn('current_booking',row)
        board=self.client.get('/api/v1/admin/room-board/',**self.headers)
        self.assertEqual([r['id'] for r in board.data['data']['rooms']],[self.normal.pk])

    def test_inactive_or_removed_hourly_rooms_are_excluded_and_empty_supported(self):
        HourlyRoom.objects.filter(physical_room=self.rooms[0]).update(is_active=False)
        PhysicalRoom.objects.filter(pk=self.rooms[1].pk).update(is_active=False)
        response=self.client.get(self.url,**self.headers)
        self.assertEqual(response.data['data']['total_rooms'],0)
        self.assertEqual(response.data['data']['rooms'],[])

    def test_business_scope_and_write_methods(self):
        other=Hotel.objects.create(core_business_id=999,name='Other')
        response=self.client.get(self.url,HTTP_X_BOOKING_ADMIN_KEY='hourly-key',HTTP_X_BOOKING_BUSINESS_ID='999')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['rooms'],[])
        self.assertEqual(self.client.get(self.url).status_code,403)
        for method in ('post','put','patch','delete'):
            response=getattr(self.client,method)(self.url,{},format='json',**self.headers)
            self.assertEqual(response.status_code,405,response.data)
        self.assertEqual(HourlyRoom.objects.filter(is_active=True).count(),2)
