from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch
from django.test import SimpleTestCase
from booking.booking_services.stay_display import hourly_confirmation_details


class HourlyConfirmationDisplayTests(SimpleTestCase):
    def booking(self, kind, start, hours):
        return SimpleNamespace(source='hourly', hotel=SimpleNamespace(timezone='Asia/Yangon'),
            hourly_stay=SimpleNamespace(start_at=start, end_at=start+timedelta(hours=hours),
                rate=SimpleNamespace(kind=kind), room_type=SimpleNamespace(name='Deluxe'), quantity=2,
                rate_snapshot={'rate_type':kind}))

    def test_hourly_uses_hotel_local_date_time_and_actual_duration(self):
        b=self.booking('hourly', datetime(2026,12,30,2,30,tzinfo=dt_timezone.utc),3)
        d=hourly_confirmation_details(b)
        self.assertEqual(d['check_in'], '30 Dec 2026, 9 AM')
        self.assertEqual(d['stay_label'], 'Hourly (3 hrs)')
        self.assertEqual(d['room_summary'], 'Room: Deluxe x 2')

    def test_day_and_cross_midnight_night_windows(self):
        for kind,start,hours,expected in [('day',datetime(2026,12,30,1,30,tzinfo=dt_timezone.utc),10,'Day Stay (8 AM - 6 PM)'),
            ('night',datetime(2026,12,30,12,30,tzinfo=dt_timezone.utc),11,'Night Stay (7 PM - 6 AM)')]:
            self.assertEqual(hourly_confirmation_details(self.booking(kind,start,hours))['stay_label'], expected)

    def test_ordinary_booking_keeps_existing_format(self):
        self.assertIsNone(hourly_confirmation_details(SimpleNamespace(source='ota')))


from django.test import TestCase, override_settings
from django.core import mail
from django.template.loader import render_to_string


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key', BOOKING_REQUIRE_BUSINESS_SCOPE=True,
                   EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class HourlyConfirmationMessageTests(TestCase):
    def test_sms_and_email_use_hourly_time_and_room_snapshot(self):
        from booking.test_hourly_multiple_rooms import HourlyMultipleRoomTests
        from booking.models import Booking
        from booking.tasks import _send_booking_confirmation_sms
        from booking.booking_services.email import send_booking_confirmation_email, build_booking_confirmation_context
        f = HourlyMultipleRoomTests(); f.setUp()
        response = f.post('bookings/', dict(f.selection, contact_name='Guest',
            contact_phone='09123456789', contact_email='guest@example.com'))
        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(pk=response.data['data']['id'])
        with patch('booking.booking_services.sms.send_custom_sms', return_value=True) as sms:
            self.assertTrue(_send_booking_confirmation_sms(str(booking.pk), 'guest'))
            message = sms.call_args.kwargs['message']
        self.assertIn('Stay: Hourly (3 hrs)', message)
        self.assertIn('Room: Double x 2', message)
        self.assertIn('Room: Deluxe x 1', message)
        self.assertNotIn('Check-out:', message)
        send_booking_confirmation_email(booking)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Stay: Hourly (3 hrs)', mail.outbox[0].body)
        self.assertNotIn('Check-out:', mail.outbox[0].body)
        context = build_booking_confirmation_context(booking, SimpleNamespace(name='Guest'))
        self.assertEqual(context['room_charge'], 'MMK 90,000')
        self.assertEqual(context['additional_charges'], 'MMK 0')
        html = render_to_string('emails/booking_confirmation.html', context)
        self.assertIn('Hourly (3 hrs)', html)
        self.assertNotIn('CHECK-OUT', html)
        self.assertNotIn('Occupancy (per room)', html)
