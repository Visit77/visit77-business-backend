from django.test import TestCase, override_settings
from booking.models import Booking, Guest, HourlyStay


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyGuestTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)
        self.guests=[{'name':'Kyaw Kyaw','phone':'091111111','email':'kyaw@example.com','nationality':'Myanmar',
            'nrc_number':'12/ABC(N)123456','identity_type':'nrc','identity_number':'12/ABC(N)123456','is_primary':True},
            {'name':'Ma Hla','phone':'092222222','email':'hla@example.com','nationality':'Myanmar','passport_number':'P123456','is_primary':False}]

    def create(self, public=False, **extra):
        url='/api/v1/public/hourly/bookings/' if public else self.base+'bookings/'
        return self.client.post(url,dict(self.payload,guests=self.guests),format='json',**({} if public else self.headers),**extra)

    def test_public_multiple_guests_are_saved_and_returned_in_detail(self):
        response=self.create(public=True)
        self.assertEqual(response.status_code,201,response.data)
        data=response.data['data'];self.assertEqual(data['guest_count'],2)
        self.assertEqual([guest['name'] for guest in data['guests']],['Kyaw Kyaw','Ma Hla'])
        self.assertTrue(data['guests'][0]['is_primary'])
        self.assertEqual(data['guests'][0]['nrc_number'],'12/ABC(N)123456')
        self.assertEqual(data['guests'][1]['passport_number'],'P123456')
        self.assertEqual(data['guests'][0]['documents'],[])
        booking=Booking.objects.get(pk=data['id'])
        self.assertEqual(booking.guests.count(),2)
        self.assertTrue(all(guest.profile.hotel_id==self.hotel.pk for guest in booking.guests.select_related('profile')))
        detail=self.client.get(f"/api/v1/public/hourly/bookings/{data['public_token']}/")
        self.assertEqual(detail.data['data']['guests'],data['guests'])
        self.assertEqual(booking.contact_name,self.payload['contact_name'])

    def test_admin_multiple_guests_search_and_idempotency_do_not_duplicate(self):
        first=self.create(HTTP_IDEMPOTENCY_KEY='multi-guests')
        second=self.create(HTTP_IDEMPOTENCY_KEY='multi-guests')
        self.assertEqual(first.status_code,201,first.data);self.assertEqual(second.status_code,200,second.data)
        self.assertEqual(first.data['data']['guests'],second.data['data']['guests'])
        self.assertEqual(Guest.objects.count(),2)
        for term in ['Kyaw','hla@example.com','092222222']:
            response=self.client.get(self.base+'guests/',{'search':term},**self.headers)
            self.assertEqual(response.data['count'],1,response.data)
            self.assertEqual(response.data['data'][0]['guest_count'],2)
        response=self.client.get(self.base+f"bookings/{first.data['data']['id']}/",**self.headers)
        self.assertEqual(response.data['data']['guest_count'],2)

    def test_primary_defaults_to_first_and_invalid_guests_create_nothing(self):
        for guests in [ [{'name':'A','is_primary':True},{'name':'B','is_primary':True}],
                [{'phone':'09'}], [{'name':'A','email':'bad'}] ]:
            response=self.client.post(self.base+'bookings/',dict(self.payload,guests=guests),format='json',**self.headers)
            self.assertEqual(response.status_code,400,response.data)
            self.assertFalse(Booking.objects.exists())
            self.assertFalse(HourlyStay.objects.exists())
        response=self.client.post(self.base+'bookings/',dict(self.payload,guests=[{'name':'A'},{'name':'B'}]),format='json',**self.headers)
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual([g['is_primary'] for g in response.data['data']['guests']],[True,False])

    def test_omitted_or_empty_guests_falls_back_to_contact(self):
        for extra in [{},{'guests':[]}]:
            response=self.client.post(self.base+'bookings/',dict(self.payload,**extra),format='json',**self.headers)
            self.assertEqual(response.status_code,201,response.data)
            guest=response.data['data']['guests'][0]
            self.assertEqual(response.data['data']['guest_count'],1)
            self.assertEqual(guest['name'],self.payload['contact_name'])
            self.assertEqual(guest['phone'],self.payload['contact_phone'])
            self.assertTrue(guest['is_primary'])
