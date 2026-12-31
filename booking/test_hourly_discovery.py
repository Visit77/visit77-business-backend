from datetime import time,timedelta
from django.test import TestCase, override_settings
from booking.models import Hotel, HourlyRate, HourlyRoom, HourlyClosure, HourlyPackageRoomType, Booking


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyDiscoveryTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)
        from unittest.mock import patch, Mock
        def directory_response(*args, **kwargs):
            ids = kwargs['json']['business_ids']
            rows = [{'id': 9000 + bid, 'biz_id': bid, 'name': 'Live directory name',
                     'images': [], 'biz': {'direct_booking_package': 'ota_pms'}} for bid in ids]
            return Mock(json=lambda: {'count': len(rows), 'data': rows,
                'total_counts': len(rows), 'top_list': [], 'seed': kwargs['params'].get('seed', '123')})
        patcher = patch('httpx.post', side_effect=directory_response)
        self.directory = patcher.start()
        self.addCleanup(patcher.stop)
        self.url='/api/v1/public/hourly/hotels/' 
        self.search={'kind':'hourly','date':self.day.isoformat(),'start_time':'09:00','duration_hours':3}

    def test_date_free_discovery_includes_any_kind_and_minimum_rate_summaries(self):
        response=self.client.get(self.url)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['count'],1)
        self.assertFalse(response.data['availability_calculated'])
        self.assertEqual(response.data['core_business_ids'],[77])
        hotel=response.data['data'][0]
        self.assertEqual(hotel['available_kinds'],['hourly'])
        self.assertEqual(hotel['from_prices'][0]['price'],10000)
        self.assertEqual(hotel['from_prices'][0]['duration_hours'],1)
        self.assertEqual(hotel['room_type_count'],1)
        self.assertFalse(Booking.objects.exists())
        HourlyRate.objects.create(package=self.package,kind='day',start_time=time(8),end_time=time(17),price=50000)
        HourlyRate.objects.create(package=self.package,kind='night',start_time=time(19),end_time=time(7),price=45000)
        response=self.client.get(self.url)
        self.assertEqual(response.data['data'][0]['available_kinds'],['day','night','hourly'])
        self.assertEqual([p['kind'] for p in response.data['data'][0]['from_prices']],['day','night','hourly'])
        self.rate.delete()
        self.assertEqual(self.client.get(self.url,{'kind':'hourly'}).data['count'],0)
        self.assertEqual(self.client.get(self.url,{'kind':'night'}).data['count'],1)
        self.package.rates.all().delete()
        self.assertEqual(self.client.get(self.url).data['count'],0)

    def test_ota_or_ota_pms_required_for_public_discovery_availability_and_new_booking(self):
        for plan in ['ota','ota_pms']:
            self.hotel.package=plan;self.hotel.inventory_mode='room_type_count';self.hotel.save()
            self.assertEqual(self.client.get(self.url).data['count'],1)
            self.assertEqual(self.client.get('/api/v1/public/hourly/availability/',self.search).data['count'],1)
        for plan in ['free','pms']:
            self.hotel.package=plan;self.hotel.save()
            self.assertEqual(self.client.get(self.url).data['count'],0)
            self.assertEqual(self.client.get('/api/v1/public/hourly/availability/',self.search).data['count'],0)
            self.assertEqual(self.client.get(f'/api/v1/public/hourly/hotels/{self.hotel.pk}/packages/').status_code,404)
            self.assertEqual(self.client.get(f'/api/v1/public/hourly/hotels/{self.hotel.core_business_id}/availability/',self.search).status_code,404)
            self.assertEqual(self.client.post('/api/v1/public/hourly/estimate/',self.payload,format='json').status_code,404)
            self.assertEqual(self.client.post('/api/v1/public/hourly/bookings/',self.payload,format='json').status_code,404)
            # Subscription minimum is a public sales rule; private hotel-admin operations remain usable.
            response=self.client.get(self.base+'availability/',self.search,**self.headers)
            self.assertEqual(response.data['count'],1,response.data)
        self.assertFalse(Booking.objects.exists())

    def test_configuration_and_public_access_controls_are_required(self):
        self.package.is_active=False;self.package.save()
        self.assertEqual(self.client.get(self.url).data['count'],0)
        self.package.is_active=True;self.package.save()
        self.room_type.core_active=False;self.room_type.save()
        self.assertEqual(self.client.get(self.url).data['count'],0)
        self.room_type.core_active=True;self.room_type.save()
        HourlyRoom.objects.filter(physical_room__hotel=self.hotel).update(is_active=False)
        self.assertEqual(self.client.get(self.url).data['count'],0)
        HourlyRoom.objects.filter(physical_room__hotel=self.hotel).update(is_active=True)
        self.hotel.access_snapshot={'public_booking_enabled':False};self.hotel.save()
        self.assertEqual(self.client.get(self.url).data['count'],0)
        self.hotel.access_snapshot={};self.hotel.is_active=False;self.hotel.save()
        self.assertEqual(self.client.get(self.url).data['count'],0)

    def test_discovery_does_not_promise_current_availability(self):
        from booking.models import PhysicalRoom
        PhysicalRoom.objects.filter(hotel=self.hotel).update(status='occupied')
        self.assertEqual(self.client.get(self.url).data['count'],1)
        self.assertEqual(self.client.get('/api/v1/public/hourly/availability/',self.search).data['count'],0)

    def test_filters_pagination_and_no_rate_or_room_types(self):
        for params in [{'core_business_ids':'999'},{'q':'no match'}]:
            self.assertEqual(self.client.get(self.url,params).data['count'],0)
        response=self.client.get(self.url,{'core_business_ids':'77','limit':1,'offset':1})
        self.assertEqual(response.data['total_counts'],1,response.data)
        self.assertEqual(response.data['data'][0]['biz']['direct_booking_package'],'ota_pms')
        self.assertEqual(self.client.get(self.url,{'kind':'bad'}).status_code,400)
        self.assertEqual(self.client.get(self.url,{'core_business_ids':'bad'}).status_code,400)
        HourlyPackageRoomType.objects.filter(package=self.package).delete()
        self.assertEqual(self.client.get(self.url).data['count'],0)

    def test_directory_contract_seed_identity_and_public_headers(self):
        response = self.client.get(self.url, {'seed': '555', 'limit': 10, 'offset': 2},
                                   HTTP_AUTHORIZATION='Bearer caller', HTTP_CF_IPCOUNTRY='MM')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['seed'], '555')
        card = response.data['data'][0]
        self.assertEqual(card['id'], 9077)
        self.assertEqual(card['booking_hotel_id'], self.hotel.id)
        self.assertEqual(card['name'], 'Live directory name')
        call = self.directory.call_args.kwargs
        self.assertEqual(call['json']['business_ids'], [77])
        self.assertEqual(call['params']['offset'], '2')
        self.assertEqual(call['headers']['Authorization'], 'Bearer caller')
        self.assertEqual(call['headers']['CF-IPCountry'], 'MM')
        self.assertEqual(self.client.get(self.url, {'limit': 0}).status_code, 400)

    def test_directory_failure_is_not_replaced_by_stale_cards(self):
        import httpx
        self.directory.side_effect = httpx.ConnectError('offline')
        self.assertEqual(self.client.get(self.url).status_code, 502)

    def test_internal_hourly_ids_use_catalog_without_core_callback(self):
        url = '/api/v1/admin/hourly/hotel-ids/'
        self.assertEqual(self.client.post(url, {'business_ids': [77]}, format='json').status_code, 403)
        for kinds, expected in [([], [77]), (['hourly'], [77]), (['day'], []), (['day', 'hourly'], [77])]:
            response = self.client.post(url, {'business_ids': [77, 999], 'kinds': kinds},
                                        format='json', HTTP_X_BOOKING_ADMIN_KEY='hourly-key')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data']['hourly_business_ids'], expected)
        self.directory.assert_not_called()

    def test_directory_dated_ids_check_real_vacancy_and_validate_selection(self):
        url = '/api/v1/admin/hourly/hotel-ids/'
        payload = {'business_ids': [77, 999], 'kinds': ['hourly'], 'search': self.search}
        headers = {'HTTP_X_BOOKING_ADMIN_KEY': 'hourly-key'}
        response = self.client.post(url, payload, format='json', **headers)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['hourly_business_ids'], [77])
        from booking.models import PhysicalRoom
        PhysicalRoom.objects.filter(hotel=self.hotel).update(status='occupied')
        response = self.client.post(url, payload, format='json', **headers)
        self.assertEqual(response.data['data']['hourly_business_ids'], [])
        payload['search'] = dict(self.search, duration_hours=7)
        self.assertEqual(self.client.post(url, payload, format='json', **headers).status_code, 400)
        self.assertFalse(Booking.objects.exists())
        self.directory.assert_not_called()

    def test_rate_summaries_include_minimum_duration_and_session_windows(self):
        self.rate.prices=[{'hours':3,'price':30000},{'hours':4,'price':40000},
                          {'hours':5,'price':50000},{'hours':6,'price':20000}]
        self.rate.save()
        HourlyRate.objects.create(package=self.package, kind='day', start_time=time(8), end_time=time(17), price=50000)
        response=self.client.post('/api/v1/admin/hourly/rate-summaries/', {'business_ids':[77,999]},
                                  format='json', HTTP_X_BOOKING_ADMIN_KEY='hourly-key')
        self.assertEqual(response.status_code,200,response.data)
        rates=response.data['data'][0]['hourly_stay_rates']
        self.assertEqual(rates['hourly']['duration_hours'],3)
        self.assertEqual(rates['hourly']['price'],30000)
        self.assertTrue(rates['hourly']['available_24_hours'])
        self.assertEqual(rates['day']['start_time'],'08:00:00')
        self.assertEqual(rates['day']['price'],50000)
        self.assertIsNone(rates['night'])

    def test_rate_summary_matches_searched_duration_and_real_vacancy(self):
        payload={'business_ids':[77], 'search':self.search}
        url='/api/v1/admin/hourly/rate-summaries/'
        response=self.client.post(url,payload,format='json',HTTP_X_BOOKING_ADMIN_KEY='hourly-key')
        self.assertEqual(response.status_code,200,response.data)
        rates=response.data['data'][0]['hourly_stay_rates']
        self.assertEqual(rates['hourly']['price'],30000)
        self.assertEqual(rates['hourly']['duration_hours'],3)
        self.assertIsNone(rates['hourly']['start_time'])
        self.assertIsNone(rates['hourly']['end_time'])
        self.assertTrue(rates['hourly']['available_24_hours'])
        self.assertIn('09:00:00', rates['hourly']['start_at'])
        self.assertTrue(rates['hourly']['availability_calculated'])
        self.assertIsNone(rates['day'])
        from booking.models import PhysicalRoom
        PhysicalRoom.objects.filter(hotel=self.hotel).update(status='occupied')
        self.assertEqual(self.client.post(url,payload,format='json',HTTP_X_BOOKING_ADMIN_KEY='hourly-key').data['data'],[])
