from django.test import TestCase, override_settings
from django.utils import timezone
from booking.models import HourlyClosure, HourlyRoom, PhysicalRoom

@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyRoomCatalogTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)
        self.url = '/api/v1/public/hourly/room-types/'

    def test_busy_closed_room_types_and_all_rates_without_date(self):
        PhysicalRoom.objects.filter(hotel=self.hotel).update(status='occupied')
        HourlyClosure.objects.create(physical_room=self.rooms[0], start_at=timezone.now())
        response = self.client.get(self.url, {'business_id': 77})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 1)
        row = response.data['data']['room_types'][0]
        self.assertEqual(row['id'], self.room_type.pk)
        self.assertEqual(response.data['data']['hotel']['core_business_id'], 77)
        self.assertIn('meal_plans', response.data['data'])
        self.assertFalse(response.data['data']['availability_calculated'])
        self.assertEqual(response.data['data']['availability_url'], f'/api/v1/public/hourly/hotels/{self.hotel.core_business_id}/availability/')
        self.assertTrue(row['hourly_enabled'])
        self.assertEqual(row['hourly_room_count'], len(self.rooms))
        self.assertTrue(row['rates']['hourly'])
        self.assertNotIn('available_room_count', row)
        self.package.rates.all().delete()
        self.assertEqual(self.client.get(self.url, {'business_id': 77}).data['count'], 1)

    def test_disabled_and_wrong_hotel_filters(self):
        self.package.is_active=False; self.package.save()
        self.assertEqual(self.client.get(self.url, {'business_id': 77}).data['count'], 0)
        self.package.is_active=True; self.package.save()
        HourlyRoom.objects.filter(physical_room__hotel=self.hotel).update(is_active=False)
        self.assertEqual(self.client.get(self.url, {'business_id': 77}).data['count'], 0)
        self.hotel.package='pms'; self.hotel.save()
        self.assertEqual(self.client.get(self.url, {'business_id': 77}).status_code, 404)
        for params in [{}, {'business_id': 'bad'}, {'business_id': 0}]:
            self.assertEqual(self.client.get(self.url, params).status_code, 400)
        self.assertEqual(self.client.get(self.url, {'business_id': 99999}).status_code, 404)

    def test_pagination(self):
        response = self.client.get(self.url, {'business_id': 77, 'limit': 1, 'offset': 2})
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['data']['room_types'], [])
