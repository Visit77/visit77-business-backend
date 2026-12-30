from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient
from booking.floor_ordering import floor_sort_key
from booking.models import Hotel, RoomType, PhysicalRoom


class FloorSortTests(SimpleTestCase):
    def test_ground_before_numeric_floors_and_numeric_ten_after_two(self):
        self.assertEqual(sorted(['10', '2', 'G', '3', '1'], key=floor_sort_key), ['G', '1', '2', '3', '10'])
        self.assertLess(floor_sort_key('GF'), floor_sort_key('1st Floor'))
        self.assertLess(floor_sort_key('2nd Floor'), floor_sort_key('10th Floor'))


@override_settings(BOOKING_ADMIN_API_KEY='key')
class RoomBoardFloorOrderTests(TestCase):
    def test_board_floor_order_and_filter(self):
        hotel = Hotel.objects.create(core_business_id=77, name='Hotel', package='ota_pms')
        room_type = RoomType.objects.create(hotel=hotel, core_room_type_id=1, name='Double')
        for index, floor in enumerate(['10', '2', 'G', '3', '1']):
            PhysicalRoom.objects.create(hotel=hotel, room_type=room_type, core_physical_room_id=index + 1,
                building='Main', floor=floor, room_number=str(index + 100))
        client = APIClient()
        client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='77')
        response = client.get('/api/v1/admin/room-board/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([room['room_number'] for room in response.data['data']['rooms']], ['102', '104', '101', '103', '100'])
        expected_fields = {'id', 'core_physical_room_id', 'building_id', 'floor_id',
            'room_number', 'building', 'is_hourly', 'timeline', 'timeline_text',
            'next_reservations', 'room_type', 'assignment', 'current_booking',
            'operational_status', 'display_status'}
        rows = response.data['data']['rooms'] + [room for floor in response.data['data']['floors'] for room in floor['rooms']]
        for room in rows:
            self.assertEqual(set(room), expected_fields)
            self.assertEqual(set(room['room_type']), {'id','core_room_type_id','name'})
        response = client.get('/api/v1/admin/room-board/', {'floor': '2'})
        self.assertEqual([room['room_number'] for room in response.data['data']['rooms']], ['101'])
