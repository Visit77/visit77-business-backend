from datetime import timedelta
from django.test import TestCase, override_settings
from booking.models import Booking, Hotel, HourlyNotification, HourlyStay


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class HourlyListTests(TestCase):
    def setUp(self):
        from booking.test_hourly_multiple_rooms import HourlyMultipleRoomTests
        HourlyMultipleRoomTests.setUp(self)
        self.room_type.core_snapshot = {'beds': [{'bed_type': 'King Bed', 'quantity': 1}],
            'room_view': 'City View', 'room_area': 301, 'area_unit': 'sqft'}
        self.room_type.save()
        result = self.client.post(self.base + 'bookings/', dict(self.selection, **self.contact), format='json', **self.headers)
        self.assertEqual(result.status_code, 201, result.data)
        self.booking_id = result.data['data']['id']
        # Legacy pre-confirmation row: list visibility still requires confirmation.
        self.notification = HourlyNotification.objects.create(booking_id=self.booking_id,event='new_booking')

    def get(self, route, params=None, headers=None):
        return self.client.get(self.base + route, params or {}, **(headers or self.headers))

    def confirm(self):
        Booking.objects.filter(pk=self.booking_id).update(status='confirmed')

    def test_booking_cards_for_every_physical_room_with_pagination(self):
        self.assertEqual(self.get('booking-list/').data['data']['count'], 0)
        self.confirm()
        response = self.get('booking-list/', {'limit': 2})
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual(data['count'], 3)
        self.assertEqual(data['total_pages'], 2)
        self.assertEqual(data['returned_count'], 2)
        self.assertTrue(data['has_next'])
        card = next(row for row in self.get('booking-list/').data['data']['rooms'] if row['room_number'] == '101')
        self.assertEqual(card['booking_id'], self.booking_id)
        self.assertEqual(card['room_type_name'], self.room_type.name)
        self.assertEqual(card['room_area_text'], '301 sqft')
        self.assertEqual(card['check_in_date'], self.day.isoformat())
        self.assertEqual(card['start_time'], '09:00:00')
        self.assertEqual(card['end_time'], '12:00:00')
        self.assertEqual(card['duration_hours'], 3)
        self.assertEqual(card['booking_quantity'], 3)
        self.assertEqual(card['quantity'], 1)
        self.assertEqual(card['amount'], 30000)
        self.assertEqual(card['guest']['name'], 'Guest')
        first_ids = {row['id'] for row in data['rooms']}
        second_ids = {row['id'] for row in self.get('booking-list/', {'limit': 2, 'offset': 2}).data['data']['rooms']}
        self.assertFalse(first_ids & second_ids)

    def test_booking_search_guest_room_type_status_and_local_date(self):
        self.confirm()
        for term, count in [('101', 1), ('Deluxe', 1), ('Guest', 3), ('09', 3)]:
            self.assertEqual(self.get('booking-list/', {'search': term}).data['data']['count'], count)
        stay = HourlyStay.objects.get(booking_id=self.booking_id)
        stay.start_at = self.start.replace(hour=1)
        stay.end_at = stay.start_at + timedelta(hours=3)
        stay.save(update_fields=['start_at', 'end_at'])
        self.assertEqual(self.get('booking-list/', {'date': self.day.isoformat()}).data['data']['count'], 3)
        self.assertEqual(self.get('booking-list/', {'date': (self.day - timedelta(days=1)).isoformat()}).data['data']['count'], 0)
        Booking.objects.filter(pk=self.booking_id).update(status='canceled')
        self.assertEqual(self.get('booking-list/').data['data']['count'], 0)
        self.assertEqual(self.get('booking-list/', {'status': 'canceled'}).data['data']['count'], 3)

    def test_notification_payload_read_noted_and_soft_delete(self):
        self.assertEqual(self.get('notification-list/').data['data']['count'], 0)
        self.confirm()
        response = self.get('notification-list/')
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual(data['unread_count'], 1)
        self.assertEqual(data['today_unread_count'], 1)
        item = data['results'][0]
        self.assertEqual(item['noti_type'], 'hourly_booking')
        self.assertFalse(item['read'])
        self.assertFalse(item['noted'])
        self.assertEqual(item['payload_data']['duration_hours'], 3)
        self.assertEqual(len(item['payload_data']['rooms']), 3)
        response = self.client.post(self.base + f'notifications/{self.notification.pk}/read/', {}, format='json', **self.headers)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['data']['noted'])
        self.assertEqual(self.get('notification-list/').data['data']['unread_count'], 0)
        self.assertEqual(self.get('notification-list/', {'read': 'false'}).data['data']['count'], 0)
        response = self.client.post(self.base + f'notifications/{self.notification.pk}/noted/', {'read': False}, format='json', **self.headers)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.get('notification-list/', {'read': 'false'}).data['data']['count'], 1)
        deleted = self.client.delete(self.base + f'notifications/{self.notification.pk}/', **self.headers)
        self.assertEqual(deleted.status_code, 200, deleted.data)
        self.notification.refresh_from_db()
        self.assertTrue(self.notification.is_deleted)
        self.assertEqual(self.get('notification-list/').data['data']['count'], 0)
        self.assertEqual(self.get('notifications/').data['count'], 0)

    def test_notification_filters_and_cancellation(self):
        self.confirm()
        HourlyNotification.objects.create(booking_id=self.booking_id, event='payment_received')
        self.assertEqual(self.get('notification-list/', {'category': 'bookings'}).data['data']['count'], 1)
        self.assertEqual(self.get('notification-list/', {'category': 'payments'}).data['data']['count'], 0)
        self.assertEqual(self.get('notification-list/', {'search': 'Deluxe'}).data['data']['count'], 1)
        self.client.post(self.base + f'bookings/{self.booking_id}/cancel/', {}, format='json', **self.headers)
        response = self.get('notification-list/', {'category': 'cancelled'})
        self.assertEqual(response.data['data']['count'], 0)

    def test_auth_business_scope_and_invalid_filters(self):
        self.confirm()
        other = Hotel.objects.create(core_business_id=999, name='Other')
        headers = dict(self.headers, HTTP_X_BOOKING_BUSINESS_ID=str(other.core_business_id))
        for route in ('booking-list/', 'notification-list/'):
            self.assertEqual(self.get(route, headers=headers).data['data']['count'], 0)
            self.assertEqual(self.client.get(self.base + route).status_code, 403)
            for params in ({'limit': 0}, {'offset': 0}, {'date': 'invalid'},
                           {'date_from': '2027-02-01', 'date_to': '2027-01-01'}):
                self.assertEqual(self.get(route, params).status_code, 400)
        denied = self.client.post(self.base + f'notifications/{self.notification.pk}/read/', {}, format='json', **headers)
        self.assertEqual(denied.status_code, 404)
        denied = self.client.delete(self.base + f'notifications/{self.notification.pk}/', **headers)
        self.assertEqual(denied.status_code, 404)
