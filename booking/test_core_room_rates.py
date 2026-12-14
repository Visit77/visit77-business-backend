from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from booking.models import Hotel, RoomType, RatePlan
from booking.views import RoomBoardView


@override_settings(BOOKING_ADMIN_API_KEY='key')
class CoreRoomRatesTests(TestCase):
    def test_rate_list_matches_room_board_and_respects_business_and_active(self):
        hotel = Hotel.objects.create(core_business_id=7529, name='Hotel')
        room = RoomType.objects.create(hotel=hotel, core_room_type_id=1976, name='Double', extra_bed_local_mmk_price=100)
        plan = RatePlan.objects.create(room_type=room, code='local', name='Local', guest_market='local',
            base_price=15000, default_price=15000, is_default=True)
        RatePlan.objects.create(room_type=room, code='hidden', name='Hidden', is_active=False)
        client = APIClient()
        client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='7529')
        url = '/api/v1/admin/core-room-types/1976/rate-plans/'
        response = client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['rate_plans'], [RoomBoardView().serialize_room_board_rate_plan(plan)])
        client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='999')
        self.assertEqual(client.get(url).status_code, 404)
        client.credentials()
        self.assertEqual(client.get(url).status_code, 403)
