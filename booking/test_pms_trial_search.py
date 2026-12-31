from datetime import timedelta
from django.test import TestCase, override_settings
from django.utils import timezone


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class PMSTrialSearchAccessTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)
        self.hotel.package='ota'
        self.hotel.save()
        self.url='/api/v1/admin/available-rooms/search/'
        self.query={'check_in':str(self.day),'check_out':str(self.day+timedelta(days=1)),
                    'adults':2,'children':0,'guest_market':'local','workflow':'check_in'}

    def test_active_trial_grants_search_without_changing_purchased_package(self):
        self.hotel.access_snapshot={'trial':{'is_active':True,'ends_at':(timezone.now()+timedelta(days=90)).isoformat()}}
        self.hotel.save()
        response=self.client.get(self.url,self.query,**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.hotel.refresh_from_db()
        self.assertEqual(self.hotel.package,'ota')
        self.assertFalse(self.hotel.public_booking_enabled)

    def test_missing_inactive_and_expired_trial_do_not_grant_ota_pms_search(self):
        for trial in [{},{'is_active':False,'ends_at':(timezone.now()+timedelta(days=90)).isoformat()},
                      {'is_active':True,'ends_at':(timezone.now()-timedelta(seconds=1)).isoformat()}]:
            self.hotel.access_snapshot={'trial':trial}
            self.hotel.save()
            response=self.client.get(self.url,self.query,**self.headers)
            self.assertEqual(response.status_code,403,response.data)
