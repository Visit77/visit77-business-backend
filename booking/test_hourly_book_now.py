from datetime import datetime, timedelta, time
from unittest.mock import patch
from zoneinfo import ZoneInfo
from django.test import TestCase, override_settings
from django.utils.dateparse import parse_datetime
from booking.models import Booking, HourlyClosure


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyBookNowTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)
        self.now = datetime(2026,12,31,11,32,27,tzinfo=ZoneInfo('Asia/Yangon'))
        self.expected = self.now.replace(minute=38,second=0)
        self.start = self.now.replace(second=0)
        self.payload.update(start_at=self.start.isoformat(), duration_hours=1)
        self.search_url = '/api/v1/public/hourly/availability/'

    def search(self, **extra):
        return self.client.get(self.search_url, dict(kind='hourly',date='2026-12-31',
            start_time='11:32',duration_hours=1,**extra))

    def test_current_minute_search_estimate_create_preserves_adjusted_session(self):
        with patch('django.utils.timezone.now', return_value=self.now):
            response=self.search()
            self.assertEqual(response.status_code,200,response.data)
            room=response.data['data'][0]['room_types'][0]
            selection=room['booking_selection']
            self.assertEqual(parse_datetime(selection['start_at']),self.expected)
            self.assertNotIn('_quote_now',selection)
            offer=room['selected_offer']
            self.assertEqual(parse_datetime(offer['end_at']),self.expected+timedelta(hours=1))
            estimate=self.client.post(self.base+'estimate/',selection,format='json',**self.headers)
            self.assertEqual(estimate.status_code,200,estimate.data)
            self.assertEqual(parse_datetime(estimate.data['data']['start_at']),self.expected)
        later=self.now+timedelta(minutes=2)
        with patch('django.utils.timezone.now', return_value=later):
            response=self.client.post(self.base+'bookings/',dict(selection,contact_name='Guest',contact_phone='09'),format='json',**self.headers)
        self.assertEqual(response.status_code,201,response.data)
        b=Booking.objects.get(pk=response.data['data']['id'])
        self.assertEqual(b.hourly_stay.start_at,self.expected)
        self.assertEqual(b.hourly_stay.end_at,self.expected+timedelta(hours=1))
        self.assertGreater(b.hold_expires_at,later)
        self.assertLessEqual(b.hold_expires_at,self.expected)

    def test_current_minute_direct_estimate_adjusts_but_create_does_not_silently_move(self):
        with patch('django.utils.timezone.now',return_value=self.now):
            estimate=self.client.post(self.base+'estimate/',self.payload,format='json',**self.headers)
            self.assertEqual(estimate.status_code,200,estimate.data)
            self.assertEqual(parse_datetime(estimate.data['data']['start_at']),self.expected)
            create=self.client.post(self.base+'bookings/',self.payload,format='json',**self.headers)
            self.assertEqual(create.status_code,400,create.data)
        self.assertFalse(Booking.objects.exists())

    def test_expired_returned_start_requires_refresh_instead_of_moving_booking(self):
        with patch('django.utils.timezone.now',return_value=self.expected+timedelta(seconds=1)):
            response=self.client.post(self.base+'bookings/',dict(self.payload,start_at=self.expected.isoformat()),format='json',**self.headers)
        self.assertEqual(response.status_code,400,response.data)
        self.assertFalse(Booking.objects.exists())

    def test_old_minutes_rejected_and_scheduled_future_unchanged(self):
        with patch('django.utils.timezone.now',return_value=self.now):
            self.assertEqual(self.client.get(self.search_url,{'kind':'hourly','date':'2026-12-31',
                'start_time':'11:31','duration_hours':1}).data['data'],[])
            response=self.client.get(self.search_url,{'kind':'hourly','date':'2026-12-31',
                'start_time':'12:00','duration_hours':1})
            self.assertEqual(parse_datetime(response.data['data'][0]['room_types'][0]['selected_offer']['start_at']),self.now.replace(hour=12,minute=0,second=0))

    def test_adjusted_window_is_revalidated_against_rates_and_closures(self):
        self.rate.available_24_hours=False;self.rate.start_time=time(8);self.rate.end_time=time(12,35);self.rate.save()
        with patch('django.utils.timezone.now',return_value=self.now):
            self.assertEqual(self.search().data['data'],[])
        self.rate.available_24_hours=True;self.rate.save()
        for room in self.rooms:
            HourlyClosure.objects.create(physical_room=room,start_at=self.expected+timedelta(minutes=59))
        with patch('django.utils.timezone.now',return_value=self.now):
            self.assertEqual(self.search().data['data'],[])

    def test_rounding_at_minute_boundary_and_midnight(self):
        from booking.hourly_services import rate_terms
        for now, expected in [(self.now.replace(second=0),self.now.replace(minute=37,second=0)),
            (self.now.replace(hour=23,minute=58),datetime(2027,1,1,0,4,tzinfo=self.now.tzinfo))]:
            data=dict(self.payload,start_at=now.replace(second=0),_quote_now=now)
            start,end,_,_=rate_terms(data,self.package,self.rate)
            self.assertEqual(start,expected)
            self.assertEqual(end-start,timedelta(hours=1))

    def test_multiple_room_types_share_adjusted_start_and_full_duration(self):
        from booking.models import RoomType, HourlyPackageRoomType, PhysicalRoom, HourlyRoom
        other = RoomType.objects.create(hotel=self.hotel,core_room_type_id=999,name='Deluxe')
        HourlyPackageRoomType.objects.create(package=self.package,room_type=other)
        physical = PhysicalRoom.objects.create(hotel=self.hotel,room_type=other,room_number='D1')
        HourlyRoom.objects.create(physical_room=physical)
        data={'hotel_id':self.hotel.pk,'rate_type':'hourly','start_at':self.start.isoformat(),
            'duration_hours':1,'rooms':[{'package_id':self.package.pk,'room_type_id':rt.pk,
                'hourly_rate_id':self.rate.pk,'quantity':1} for rt in (self.room_type,other)]}
        with patch('django.utils.timezone.now',return_value=self.now):
            response=self.client.post(self.base+'estimate/',data,format='json',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        payload=response.data['data']
        self.assertEqual(parse_datetime(payload['start_at']),self.expected)
        self.assertTrue(all(parse_datetime(row['start_at'])==self.expected for row in payload['rooms']))
        data.update(start_at=payload['start_at'],contact_name='Guest',contact_phone='09')
        with patch('django.utils.timezone.now',return_value=self.now+timedelta(seconds=30)):
            created=self.client.post(self.base+'bookings/',data,format='json',**self.headers)
        self.assertEqual(created.status_code,201,created.data)
        self.assertEqual(Booking.objects.get(pk=created.data['data']['id']).hourly_stay.start_at,self.expected)
