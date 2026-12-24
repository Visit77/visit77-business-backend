import json
from datetime import time
from urllib.parse import urlencode

from django.test import TestCase, override_settings
from booking.models import Booking, HourlyRate, HourlyRoom, PhysicalRoom


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyMultipartTests(TestCase):
    def setUp(self):
        from booking.test_hourly_multiple_rooms import HourlyMultipleRoomTests
        HourlyMultipleRoomTests.setUp(self)

    def form(self, *, plural=False):
        fields = {'core_business_id': str(self.hotel.core_business_id),
                  'rate_type': 'hourly', 'start_at': self.start.isoformat(), 'duration_hours': '3',
                  'contact_name': 'Guest', 'contact_phone': '555', 'contact_email': '', 'special_request': ''}
        root = 'rooms' if plural else 'room'
        for index, row in enumerate(self.selection['rooms']):
            for key, value in row.items():
                fields[f'{root}[{index}][{key}]'] = str(value)
        root = 'guests' if plural else 'guest'
        fields.update({f'{root}[0][name]': 'Guest', f'{root}[0][phone]': '555',
                       f'{root}[0][email]': '', f'{root}[0][is_primary]': 'true'})
        return fields

    def test_multipart_estimate_matches_json_quote(self):
        endpoint = '/api/v1/public/hourly/estimate/'
        expected = self.client.post(endpoint, self.selection, format='json')
        result = self.client.post(endpoint, self.form(), format='multipart')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['data'], expected.data['data'])

    def test_screenshot_night_payload_creates_multiple_types_and_guest(self):
        HourlyRate.objects.create(package=self.package, kind='night', start_time=time(17), end_time=time(7), price=45000)
        for number in ('D2', 'D3'):
            room = PhysicalRoom.objects.create(hotel=self.hotel, room_type=self.other, room_number=number)
            HourlyRoom.objects.create(physical_room=room)
        fields = self.form()
        fields.update(rate_type='night', start_at=self.start.replace(hour=17).isoformat(), coupon_ids='[]')
        fields.pop('duration_hours')
        for index, quantity in ((0, 1), (1, 3)):
            fields.pop(f'room[{index}][hourly_rate_id]')
            fields.update({f'room[{index}][quantity]': str(quantity), f'room[{index}][extra_beds]': '0',
                f'room[{index}][breakfast_selected]': 'false',
                f'room[{index}][preferences][preference_standard]': 'large_bed',
                f'room[{index}][preferences][smoking_type]': 'non_smoking'})
        response = self.client.post('/api/v1/public/hourly/bookings/', fields, format='multipart', HTTP_IDEMPOTENCY_KEY='night-form')
        self.assertEqual(response.status_code, 201, response.data)
        data = response.data['data']
        self.assertEqual(data['quantity'], 4)
        self.assertEqual(data['start_time'], '17:00:00')
        self.assertEqual(data['end_time'], '07:00:00')
        self.assertEqual(data['guest_count'], 1)
        self.assertTrue(data['guests'][0]['is_primary'])
        booking = Booking.objects.get(pk=data['id'])
        self.assertEqual(booking.hourly_stay.reservations.count(), 4)
        self.assertEqual(booking.grand_total, 207400)
        repeated = self.client.post('/api/v1/public/hourly/bookings/', fields, format='multipart', HTTP_IDEMPOTENCY_KEY='night-form')
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertEqual(booking.invoices.count(), 1)
        self.assertEqual(booking.guests.count(), 1)

    def test_plural_brackets_and_urlencoded_data(self):
        fields = self.form(plural=True)
        response = self.client.post('/api/v1/public/hourly/bookings/', urlencode(fields),
            content_type='application/x-www-form-urlencoded')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(len(response.data['data']['rooms']), 2)
        self.assertEqual(response.data['data']['grand_total'], 103800)

    def test_json_encoded_arrays_in_multipart(self):
        fields = {key: str(value) for key, value in self.selection.items() if key != 'rooms'}
        fields.update(rooms=json.dumps(self.selection['rooms']), guests=json.dumps([{'name': 'A', 'is_primary': True}]),
                      contact_name='Guest', contact_phone='555')
        response = self.client.post('/api/v1/public/hourly/bookings/', fields, format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['guests'][0]['name'], 'A')

    def test_admin_scope_and_physical_room_selection(self):
        fields = self.form()
        fields.update(core_business_id='99999', hotel_id='99999')
        fields['room[0][physical_room_ids]'] = json.dumps([room.pk for room in self.rooms])
        fields['room[1][physical_room_ids]'] = json.dumps([self.extra.pk])
        estimate = self.client.post(self.base + 'estimate/', fields, format='multipart', **self.headers)
        self.assertEqual(estimate.status_code, 200, estimate.data)
        response = self.client.post(self.base + 'bookings/', fields, format='multipart', **self.headers)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['core_business_id'], self.hotel.core_business_id)

    def test_public_physical_selection_rejected_for_estimate_and_creation(self):
        fields = self.form()
        fields['room[0][physical_room_ids]'] = json.dumps([room.pk for room in self.rooms])
        for route in ('estimate/', 'bookings/'):
            response = self.client.post('/api/v1/public/hourly/' + route, fields, format='multipart')
            self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Booking.objects.exists())

    def test_malformed_sparse_and_conflicting_arrays_create_nothing(self):
        cases = []
        bad_json = self.form(); bad_json['rooms'] = 'not-json'; cases.append(bad_json)
        sparse = self.form(); sparse['guest[1][name]'] = sparse.pop('guest[0][name]')
        for key in ('phone', 'email', 'is_primary'):
            sparse.pop(f'guest[0][{key}]')
        cases.append(sparse)
        mixed = self.form(); mixed['rooms'] = json.dumps(self.selection['rooms']); cases.append(mixed)
        duplicate = self.form(); duplicate['rooms[0][quantity]'] = '1'; cases.append(duplicate)
        for fields in cases:
            result = self.client.post('/api/v1/public/hourly/bookings/', fields, format='multipart')
            self.assertEqual(result.status_code, 400, result.data)
        self.assertFalse(Booking.objects.exists())
