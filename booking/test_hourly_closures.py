from datetime import timedelta
from django.test import TestCase, override_settings
from booking.models import HourlyClosure

@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyClosureSelectionTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)

    def post(self, endpoint, payload):
        return self.client.post(self.base+endpoint, payload, format='json', **self.headers)

    def close(self, **data):
        return self.post('closures/', data)

    def test_specific_rooms_scheduled_inclusive_dates_and_reopen(self):
        response = self.close(physical_room_ids=[r.pk for r in self.rooms], closure_mode='scheduled',
                              start_date=str(self.day), end_date=str(self.day), room_type_id=self.room_type.pk)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(len(response.data['data']), len(self.rooms))
        for row in HourlyClosure.objects.all():
            self.assertEqual(row.end_at-row.start_at, timedelta(days=1))
        response = self.close(physical_room_ids=[self.rooms[0].pk], closure_mode='scheduled',
                              start_date=str(self.day), end_date=str(self.day))
        self.assertEqual(response.status_code, 400)
        closure = HourlyClosure.objects.first()
        self.assertEqual(self.client.delete(self.base+f'closures/{closure.pk}/', **self.headers).status_code, 200)

    def test_all_close_now_is_indefinite(self):
        response = self.close(close_all=True, room_type_id=self.room_type.pk, closure_mode='close_now')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(HourlyClosure.objects.count(), len(self.rooms))
        self.assertFalse(HourlyClosure.objects.filter(end_at__isnull=False).exists())

    def test_selection_errors_do_not_partially_close_rooms(self):
        for data in [dict(close_all=True), dict(physical_room_ids=[self.rooms[0].pk, 999999]),
                     dict(physical_room_ids=[self.rooms[0].pk]*2),
                     dict(close_all=True, room_type_id=self.room_type.pk, physical_room_ids=[self.rooms[0].pk])]:
            response = self.close(closure_mode='close_now', **data)
            self.assertEqual(response.status_code, 400, response.data)
            self.assertFalse(HourlyClosure.objects.exists())

    def test_conflicting_booking_rolls_back_entire_batch(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.book(self, physical_room_ids=[self.rooms[0].pk])
        response = self.close(physical_room_ids=[r.pk for r in self.rooms], closure_mode='scheduled',
                              start_date=str(self.day), end_date=str(self.day))
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(HourlyClosure.objects.exists())
