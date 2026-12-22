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

    def test_one_condition_even_nonoverlap_and_selective_scheduled_reopen(self):
        ids = [r.pk for r in self.rooms]
        response = self.close(physical_room_ids=ids, closure_mode='scheduled',
                              start_date=str(self.day), end_date=str(self.day))
        self.assertEqual(response.status_code, 201, response.data)
        response = self.close(physical_room_ids=[ids[0]], closure_mode='scheduled',
                              start_date=str(self.day+timedelta(days=5)), end_date=str(self.day+timedelta(days=5)))
        self.assertEqual(response.status_code, 400)
        listing = self.client.get(self.base+'rooms/', {'room_type_id':self.room_type.pk,'reopen':True}, **self.headers)
        self.assertEqual(len(listing.data['data']), len(ids))
        self.assertEqual(listing.data['data'][0]['close_status'], 'scheduled_close')
        response = self.post('closures/reopen/', {'physical_room_ids':[ids[0]]})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['reopened_room_ids'], [ids[0]])
        detail = self.client.get(self.base+f'rooms/{ids[0]}/', **self.headers)
        self.assertEqual(detail.data['data']['close_status'], 'available_now')
        self.assertIsNone(detail.data['data']['close_condition'])
        self.assertEqual(HourlyClosure.objects.filter(is_active=True).count(), len(ids)-1)
        response = self.post('closures/reopen/', {'room_type_id':self.room_type.pk,'reopen_all':True})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(HourlyClosure.objects.filter(is_active=True).exists())

    def test_close_now_detail_and_foreign_reopen_is_atomic(self):
        ids = [r.pk for r in self.rooms]
        self.close(physical_room=ids[0], closure_mode='close_now')
        detail = self.client.get(self.base+f'rooms/{ids[0]}/', **self.headers)
        self.assertEqual(detail.data['data']['close_status'], 'close_now')
        response = self.post('closures/reopen/', {'physical_room_ids':[ids[0],9999999]})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(HourlyClosure.objects.filter(is_active=True).exists())

    def test_close_selection_list_excludes_now_and_future_closures(self):
        ids = [r.pk for r in self.rooms]
        self.close(physical_room=ids[0], closure_mode='scheduled',
                   start_date=str(self.day), end_date=str(self.day))
        response = self.client.get(self.base+'rooms/', {'room_type_id': self.room_type.pk, 'close': 'true'}, **self.headers)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual({r['id'] for r in response.data['data']}, set(ids[1:]))
        self.assertTrue(all(r['close_status']=='available_now' for r in response.data['data']))
        self.post('closures/reopen/', {'physical_room_ids':[ids[0]]})
        self.close(physical_room=ids[0], closure_mode='close_now')
        response = self.client.get(self.base+'rooms/', {'close': True}, **self.headers)
        self.assertNotIn(ids[0], [r['id'] for r in response.data['data']])
        response = self.client.get(self.base+'rooms/', {'close': True, 'reopen': True}, **self.headers)
        self.assertEqual(response.status_code, 400)

    def test_room_selection_filters_selected_and_unselected(self):
        from booking.models import HourlyRoom, PhysicalRoom
        extra = PhysicalRoom.objects.create(hotel=self.hotel,room_type=self.room_type,room_number='UNSELECTED')
        url=self.base+'room-selection/'
        for selected, expected in [('false',{extra.pk}), ('true',{r.pk for r in self.rooms})]:
            response=self.client.get(url,{'room_type_id':self.room_type.pk,'is_selected':selected},**self.headers)
            self.assertEqual(response.status_code,200,response.data)
            self.assertEqual({row['id'] for row in response.data['data']},expected)
        response=self.client.get(url,{'room_type_id':self.room_type.pk},**self.headers)
        self.assertEqual(len(response.data['data']),len(self.rooms)+1)
        self.assertEqual(self.client.get(url,{'is_selected':'bad'},**self.headers).status_code,400)
