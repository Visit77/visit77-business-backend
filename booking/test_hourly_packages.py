from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from booking.models import Hotel, HourlyPackage, HourlyRate, HourlyPackageRoomType, RoomType
from booking.hourly_packages import package_name


@override_settings(BOOKING_ADMIN_API_KEY='key')
class HourlyPackageNamingTests(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(core_business_id=77, name='Hotel', inventory_mode='physical_room')
        self.client = APIClient()
        self.headers = {'HTTP_X_BOOKING_ADMIN_KEY':'key','HTTP_X_BOOKING_BUSINESS_ID':'77'}
        self.url = '/api/v1/admin/hourly/packages/'

    def test_defaults_and_deleted_names_are_never_reused(self):
        self.assertEqual(list(self.hotel.hourly_packages.values_list('name',flat=True)), ['Time Slot Package A','Time Slot Package B'])
        a=self.hotel.hourly_packages.first()
        self.assertEqual(self.client.delete(f'{self.url}{a.pk}/',**self.headers).status_code,200)
        response=self.client.post(self.url,{},format='json',**self.headers)
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(response.data['data']['name'],'Time Slot Package C')
        self.hotel.save()
        response=self.client.post(self.url,{},format='json',**self.headers)
        self.assertEqual(response.data['data']['name'],'Time Slot Package D')
        self.assertFalse(self.hotel.hourly_packages.filter(name='Time Slot Package A').exists())
        other=Hotel.objects.create(core_business_id=88,name='Other')
        self.assertEqual(list(other.hourly_packages.values_list('name',flat=True)), ['Time Slot Package A','Time Slot Package B'])

    def test_generated_names_cannot_be_renamed_by_client(self):
        response=self.client.post(self.url,{'name':'Custom'},format='json',**self.headers)
        self.assertEqual(response.data['data']['name'],'Time Slot Package C')
        pk=response.data['data']['id']
        response=self.client.patch(f'{self.url}{pk}/',{'name':'Time Slot Package A'},format='json',**self.headers)
        self.assertEqual(response.data['data']['name'],'Time Slot Package C')
        self.assertEqual(self.client.delete(f'{self.url}{pk}/',**self.headers).status_code,200)
        response=self.client.post(self.url,{},format='json',**self.headers)
        self.assertEqual(response.data['data']['name'],'Time Slot Package D')

    def test_alphabet_rollover_repeats_letters_after_z(self):
        self.assertEqual([package_name(n) for n in [26,27,28,29,52,53]],
            ['Time Slot Package Z','Time Slot Package AA','Time Slot Package BB','Time Slot Package CC','Time Slot Package ZZ','Time Slot Package AAA'])
        Hotel.objects.filter(pk=self.hotel.pk).update(hourly_package_sequence=25)
        for expected in ['Time Slot Package Z','Time Slot Package AA','Time Slot Package BB','Time Slot Package CC']:
            response=self.client.post(self.url,{},format='json',**self.headers)
            self.assertEqual(response.data['data']['name'],expected,response.data)

    def test_deletion_requires_no_room_types_or_any_rate(self):
        package=self.hotel.hourly_packages.first()
        url=f'{self.url}{package.pk}/'
        rt=RoomType.objects.create(hotel=self.hotel,core_room_type_id=1,name='Room')
        HourlyPackageRoomType.objects.create(package=package,room_type=rt)
        self.assertEqual(self.client.delete(url,**self.headers).status_code,400)
        package.room_type_links.all().delete()
        for kind in ['day','night','hourly']:
            rate=HourlyRate.objects.create(package=package,kind=kind)
            self.assertEqual(self.client.delete(url,**self.headers).status_code,400)
            rate.delete()
        self.assertEqual(self.client.delete(url,**self.headers).status_code,200)


    def test_package_create_has_no_configuration_input_or_currency(self):
        response=self.client.post(self.url,{},format='json',**self.headers)
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(response.data['data']['name'],'Time Slot Package C')
        self.assertNotIn('currency',response.data['data'])
        self.assertEqual(response.data['data']['room_types'],[])
        self.assertEqual(response.data['data']['rates'],[])
        response=self.client.post(self.url,**self.headers)
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(response.data['data']['name'],'Time Slot Package D')
