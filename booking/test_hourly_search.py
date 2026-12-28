from datetime import timedelta, time
from django.test import TestCase, override_settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import ValidationError
from booking.models import (Booking, HourlyRate, HourlyClosure, HourlyReservation, Hotel,
    RoomType, PhysicalRoom, HourlyPackageRoomType, HourlyRoom)


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlySearchTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)
        self.day_rate=HourlyRate.objects.create(package=self.package,kind='day',start_time=time(8),end_time=time(17),price=50000)
        self.night_rate=HourlyRate.objects.create(package=self.package,kind='night',start_time=time(19),end_time=time(7),price=45000,breakfast_included=True)
        self.url='/api/v1/public/hourly/availability/'

    def request(self, **params):
        return self.client.get(self.url,{'kind':'hourly','date':self.day.isoformat(),'start_time':'09:00','duration_hours':3,**params})

    def first_room(self,response):
        self.assertEqual(response.status_code,200,response.data)
        return response.data['data'][0]['room_types'][0]

    def test_search_kind_date_requires_no_package_or_room_id_and_does_not_hold_rooms(self):
        response=self.request()
        room=self.first_room(response)
        self.assertEqual(response.data['count'],1)
        self.assertEqual(response.data['core_business_ids'],[77])
        self.assertEqual(room['available_rooms'],2)
        self.assertEqual(room['matched_rate_id'],self.rate.pk)
        self.assertEqual(room['selected_offer']['grand_total'],30000)
        self.assertIsNone(room['rates']['day'])
        self.assertIsNone(room['rates']['night'])
        self.assertEqual(len(room['rates']['hourly']),1)
        self.assertEqual(len(room['rates']['hourly'][0]['prices']),1)
        self.assertEqual(room['rates']['hourly'][0]['prices'][0]['hours'],3)
        self.assertFalse(room['refundable'])
        self.assertFalse(room['rates']['hourly'][0]['refundable'])
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(HourlyReservation.objects.exists())
        self.assertEqual(response.data['data'][0]['from_prices'],[{'currency':'MMK','price':30000}])

    def test_day_and_night_infer_configured_times_in_hotel_timezone(self):
        for kind,rate,hour in [('day',self.day_rate,8),('night',self.night_rate,19)]:
            response=self.client.get(self.url,{'kind':kind,'date':self.day.isoformat()})
            room=self.first_room(response)
            self.assertEqual(room['matched_rate_id'],rate.pk)
            self.assertIsNone(room['rates']['hourly'])
            self.assertIsNone(room['rates']['night' if kind == 'day' else 'day'])
            self.assertIn(f'T{hour:02d}:00:00+06:30',room['selected_offer']['start_at'])
            if kind=='night':
                self.assertTrue(room['selected_offer']['end_at'].startswith((self.day+timedelta(days=1)).isoformat()+'T07:00'))
            self.assertNotIn('hourly_rate_id',room['booking_selection'])

    def test_available_selection_can_be_estimated_and_booked_with_frozen_non_refund_policy(self):
        room=self.first_room(self.request())
        selection=room['booking_selection']
        response=self.client.post('/api/v1/public/hourly/estimate/',selection,format='json')
        self.assertEqual(response.status_code,200,response.data)
        self.assertFalse(response.data['data']['refundable'])
        response=self.client.post('/api/v1/public/hourly/bookings/',dict(selection,contact_name='Guest',contact_phone='09'),format='json')
        self.assertEqual(response.status_code,201,response.data)
        booking=Booking.objects.get(pk=response.data['data']['id'])
        self.assertFalse(response.data['data']['refundable'])
        self.assertEqual(booking.cancellation_policy_snapshot,{'type':'non_refundable','refundable':False})
        from booking.services import record_payment,refund_payment,refund_quote
        payment=record_payment(booking,{'amount':booking.grand_total,'provider':'cash','status':'paid'},auto_assign=False)
        self.assertEqual(refund_quote(booking)['refundable_remaining'],0)
        with self.assertRaisesMessage(ValidationError,'non-refundable'):
            refund_payment(payment,1)
        payment.refresh_from_db()
        self.assertEqual(payment.refunded_amount,0)

    def test_search_and_create_agree_on_closures_and_exact_interval(self):
        HourlyClosure.objects.create(physical_room=self.rooms[0],start_at=self.start,end_at=self.start+timedelta(hours=1))
        self.assertEqual(self.request(quantity=2).data['data'],[])
        response=self.request()
        room=self.first_room(response)
        self.assertEqual(room['available_rooms'],1)
        data=room['booking_selection']
        response=self.client.post('/api/v1/public/hourly/bookings/',dict(data,contact_name='Guest',contact_phone='09'),format='json')
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(self.request().data['data'],[])

    def test_windows_and_offered_durations_are_respected(self):
        self.rate.available_24_hours=False;self.rate.start_time=time(8);self.rate.end_time=time(17)
        self.rate.prices=[{'hours':n,'price':20000} for n in range(3,7)];self.rate.save()
        self.assertEqual(self.first_room(self.request(duration_hours=1))['selected_offer']['duration_hours'],3)
        self.assertEqual(self.request(start_time='15:00').data['data'],[])
        self.assertEqual(self.request(start_time='14:00').data['count'],1)

    def test_nearest_longer_duration_is_bookable_and_sorted_before_cheaper_longer_hotels(self):
        from booking.models import HourlyPackage
        self.rate.prices = [{'hours': 4, 'price': '40000'}, {'hours': 6, 'price': '10000'}]
        self.rate.save()
        hotel = Hotel.objects.create(core_business_id=88, name='Exact', package='ota_pms')
        rt = RoomType.objects.create(hotel=hotel, core_room_type_id=88, name='Exact room')
        room = PhysicalRoom.objects.create(hotel=hotel, room_type=rt, room_number='1')
        HourlyRoom.objects.create(physical_room=room)
        package = HourlyPackage.objects.create(hotel=hotel, name='Exact package')
        HourlyPackageRoomType.objects.create(package=package, room_type=rt)
        HourlyRate.objects.create(package=package, kind='hourly', available_24_hours=True,
            prices=[{'hours':3,'price':'90000'}])
        response = self.request()
        self.assertEqual(response.data['core_business_ids'], [88,77])
        fallback = response.data['data'][1]['room_types'][0]
        self.assertEqual(fallback['selected_offer']['duration_hours'],4)
        self.assertEqual(fallback['rates']['hourly'][0]['prices'],[{'hours':4,'price':40000.0}])
        estimate = self.client.post('/api/v1/public/hourly/estimate/',fallback['booking_selection'],format='json')
        self.assertEqual(estimate.status_code,200,estimate.data)
        self.assertEqual(estimate.data['data']['duration_hours'],4)
        ids = self.client.post('/api/v1/admin/hourly/hotel-ids/',
            {'business_ids':[77,88],'search':{'kind':'hourly','date':self.day.isoformat(),
             'start_time':'09:00','duration_hours':3}},format='json',HTTP_X_BOOKING_ADMIN_KEY='hourly-key')
        self.assertEqual(ids.data['data']['hourly_business_ids'],[88,77])
        self.assertEqual(self.request(duration_hours=5).data['core_business_ids'],[77])
        HourlyClosure.objects.create(physical_room=self.rooms[0],start_at=self.start+timedelta(hours=3),end_at=self.start+timedelta(hours=7))
        HourlyClosure.objects.create(physical_room=self.rooms[1],start_at=self.start+timedelta(hours=3),end_at=self.start+timedelta(hours=7))
        self.assertEqual(self.request().data['core_business_ids'],[88])

    def test_public_filters_and_admin_scope_remain_independent_of_ota_mode(self):
        self.hotel.inventory_mode='room_type_count';self.hotel.save()
        self.room_type.booking_enabled=False;self.room_type.room_price_setup=False;self.room_type.save()
        self.assertEqual(self.request().data['count'],1)
        self.assertEqual(self.request(core_business_ids='999').data['count'],0)
        self.assertEqual(self.request(core_business_ids='77').data['count'],1)
        self.assertEqual(self.request(q='no match').data['count'],0)
        url=f'/api/v1/public/hourly/hotels/{self.hotel.core_business_id}/availability/'
        response=self.client.get(url,{'kind':'day','date':self.day.isoformat()})
        self.assertEqual(response.status_code,200,response.data)
        other=Hotel.objects.create(core_business_id=88,name='Other')
        params={'kind':'day','date':self.day.isoformat(),'hotel_id':other.pk}
        response=self.client.get('/api/v1/admin/hourly/availability/',params,**self.headers)
        self.assertEqual(response.data['data'][0]['id'],self.hotel.pk)
        self.hotel.access_snapshot={'public_booking_enabled':False};self.hotel.save()
        self.assertEqual(self.request().data['data'],[])

    def test_invalid_search_inputs_and_empty_results(self):
        for params in [{'kind':'bad','date':self.day.isoformat()},
            {'kind':'hourly','date':self.day.isoformat()},
            {'kind':'hourly','date':self.day.isoformat(),'start_time':'09:00','duration_hours':7},
            {'kind':'night','date':'bad'}, {'kind':'day'}]:
            self.assertEqual(self.client.get(self.url,params).status_code,400,params)
        self.assertEqual(self.request(date='2000-01-01').data['data'],[])
        self.assertEqual(self.request(core_business_ids='bad').status_code,400)
        self.assertEqual(self.request(limit=0).status_code,400)
        self.assertEqual(self.request(offset=1,limit=1).data['returned_count'],1)

    def test_snapshot_batches_room_queries_and_multiple_types_share_rate_catalog(self):
        for i in range(3):
            room_type=RoomType.objects.create(hotel=self.hotel,core_room_type_id=20+i,name=f'Extra {i}')
            HourlyPackageRoomType.objects.create(package=self.package,room_type=room_type)
            room=PhysicalRoom.objects.create(hotel=self.hotel,room_type=room_type,room_number=f'X{i}')
            HourlyRoom.objects.create(physical_room=room)
        with CaptureQueriesContext(connection) as queries:
            response=self.request()
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['total_room_type_count'],4)
        self.assertLessEqual(len(queries),12,[q['sql'] for q in queries])

    def test_search_inventory_matches_quote_for_overnight_reservations_and_buffers(self):
        from booking.test_hourly import HourlyTests
        from booking.models import RoomAssignment
        booking,booked=HourlyTests.overnight(self)
        RoomAssignment.objects.create(booking_room=booked,physical_room=self.rooms[0])
        room=self.first_room(self.request()) # 09:00–12:30 overlaps overnight noon arrival.
        self.assertEqual(room['available_rooms'],1)
        room=self.first_room(self.request(duration_hours=2)) # 09:00–11:30 fits before arrival.
        self.assertEqual(room['available_rooms'],2)
        from booking.hourly_services import quote
        selection=room['booking_selection']
        from django.utils.dateparse import parse_datetime
        selection=dict(selection,start_at=parse_datetime(selection['start_at']))
        self.assertEqual(quote(selection)[0]['available_room_count'],room['available_rooms'])

    def test_unassigned_overnight_capacity_blocks_search_but_ota_count_allotment_does_not(self):
        from booking.test_hourly import HourlyTests
        booking,booked=HourlyTests.overnight(self,quantity=2)
        self.assertEqual(self.request(start_time='14:00').data['data'],[])
        booking.source='ota';booking.inventory_mode='room_type_count';booking.save()
        self.assertEqual(self.first_room(self.request(start_time='14:00'))['available_rooms'],2)

    def test_day_night_ignore_hourly_fields_before_validation_get_and_post(self):
        for kind in ('day', 'night'):
            data = {'kind': kind, 'date': self.day.isoformat()}
            expected = self.client.get(self.url, data).data
            for extras in [{'start_time': '13:00', 'duration_hours': 3},
                           {'start_time': '', 'duration_hours': ''},
                           {'start_time': 'invalid', 'duration_hours': 999}]:
                for method in ('get', 'post'):
                    kwargs = {'format': 'json'} if method == 'post' else {}
                    response = getattr(self.client, method)(self.url, dict(data, **extras), **kwargs)
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertEqual(response.data, expected)

    def test_today_day_stay_can_book_remaining_session_at_full_price(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from unittest.mock import patch
        from booking.hourly_services import create_stay
        now = datetime.combine(self.day, time(16, 21), tzinfo=ZoneInfo(self.hotel.timezone))
        with patch('django.utils.timezone.now', return_value=now):
            response = self.client.get(self.url, {'kind': 'day', 'date': self.day.isoformat()})
            room = self.first_room(response)
            offer = room['selected_offer']
            self.assertEqual(datetime.fromisoformat(offer['start_at']), now)
            self.assertEqual(datetime.fromisoformat(offer['end_at']).hour, 17)
            self.assertEqual(offer['unit_price'], 50000)
            self.assertAlmostEqual(offer['duration_hours'], 39/60)
            selection = dict(room['booking_selection'], contact_name='Late guest', contact_phone='09')
            selection['start_at'] = datetime.fromisoformat(selection['start_at'])
            stay, created = create_stay(selection)
            self.assertTrue(created)
            self.assertEqual(stay.start_at, now)
            self.assertGreater(stay.booking.hold_expires_at, now)
            self.assertLessEqual(stay.booking.hold_expires_at, stay.end_at)
        for at in [time(17), time(18)]:
            with patch('django.utils.timezone.now', return_value=datetime.combine(self.day, at, tzinfo=now.tzinfo)):
                response = self.client.get(self.url, {'kind': 'day', 'date': self.day.isoformat()})
                self.assertEqual(response.data['data'], [])

    def test_hotel_availability_path_uses_core_business_id_and_forces_scope(self):
        response = self.client.get(f'/api/v1/public/hourly/hotels/{self.hotel.core_business_id}/availability/',
                                   {'kind': 'day', 'date': self.day.isoformat(), 'hotel_id': 99999})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['hotel']['core_business_id'], self.hotel.core_business_id)
        self.assertTrue(response.data['data']['availability_calculated'])
        self.assertTrue(response.data['data']['room_types'][0]['selected_offer'])
        room = response.data['data']['room_types'][0]
        self.assertIn('available_rooms', room)
        self.assertNotIn('available_room_count', room)
        self.assertIn('available_rooms', room['selected_offer'])
        self.assertNotIn('available_room_count', room['selected_offer'])
        self.assertEqual(self.client.get('/api/v1/public/hourly/hotels/9999999/availability/',
                                         {'kind': 'day', 'date': self.day.isoformat()}).status_code, 404)

    def test_one_hotel_availability_empty_and_room_type_pagination_keep_hotel(self):
        url = f'/api/v1/public/hourly/hotels/{self.hotel.core_business_id}/availability/'
        data = {'kind': 'day', 'date': self.day.isoformat()}
        response = self.client.get(url, dict(data, limit=1, offset=2))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['data']['room_types'], [])
        PhysicalRoom.objects.filter(hotel=self.hotel).update(status='occupied')
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 0)
        self.assertEqual(response.data['data']['hotel']['core_business_id'], self.hotel.core_business_id)
        self.assertEqual(response.data['data']['room_types'], [])
        self.assertIn('meal_plans', response.data['data'])
        self.assertTrue(response.data['data']['availability_calculated'])
