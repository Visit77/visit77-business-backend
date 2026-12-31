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
        self.assertEqual(d['check_in'], '30 Dec 2026')
        self.assertEqual(d['check_in_time'], '')
        self.assertEqual(d['stay_time_range'], '9 AM – 12 PM')
        self.assertEqual(d['stay_type_label'], 'Hourly (3hrs)')
        self.assertEqual(d['stay_label'], 'Hourly (3 hrs)')
        self.assertEqual(d['room_summary'], 'Room: Deluxe x 2')

    def test_day_and_cross_midnight_night_windows(self):
        for kind,start,hours,expected in [('day',datetime(2026,12,30,1,30,tzinfo=dt_timezone.utc),10,'Day Stay (8 AM - 6 PM)'),
            ('night',datetime(2026,12,30,12,30,tzinfo=dt_timezone.utc),11,'Night Stay (7 PM - 6 AM)')]:
            self.assertEqual(hourly_confirmation_details(self.booking(kind,start,hours))['stay_label'], expected)

    def test_email_stay_matches_two_hour_afternoon_example(self):
        b=self.booking('hourly',datetime(2026,12,31,7,tzinfo=dt_timezone.utc),2)
        details=hourly_confirmation_details(b)
        self.assertEqual(details['check_in'],'31 Dec 2026')
        self.assertEqual(details['check_in_time'],'')
        self.assertEqual(details['stay_time_range'],'1:30 PM – 3:30 PM')
        self.assertEqual(details['stay_type_label'],'Hourly (2hrs)')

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
        self.assertIn('Stay: 9 AM – 12 PM / Hourly (3hrs)', message)
        self.assertIn('Room: Double x 2', message)
        self.assertIn('Room: Deluxe x 1', message)
        self.assertNotIn('Check-out:', message)
        send_booking_confirmation_email(booking)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Stay: 9 AM – 12 PM / Hourly (3hrs)', mail.outbox[0].body)
        self.assertNotIn('Check-out:', mail.outbox[0].body)
        context = build_booking_confirmation_context(booking, SimpleNamespace(name='Guest'))
        self.assertEqual(context['room_charge'], 'MMK 90,000')
        self.assertEqual(context['additional_charges'], 'MMK 0')
        html = render_to_string('emails/booking_confirmation.html', context)
        self.assertIn('Hourly (3hrs)', html)
        self.assertIn('9 AM – 12 PM', html)
        self.assertNotIn('CHECK-OUT', html)
        self.assertNotIn('Occupancy (per room)', html)

    def make_hourly_booking(self):
        from booking.test_hourly_multiple_rooms import HourlyMultipleRoomTests
        from booking.models import Booking
        f = HourlyMultipleRoomTests(); f.setUp()
        response = f.post('bookings/', dict(f.selection, contact_name='Guest',
            contact_phone='09123456789', contact_email='guest@example.com'))
        self.assertEqual(response.status_code, 201, response.data)
        booking = Booking.objects.get(pk=response.data['data']['id'])
        booking.hotel.core_snapshot = {'booking_notification_phone_number': '09999999999',
            'booking_notification_email': 'hotel@example.com'}
        booking.hotel.save(update_fields=['core_snapshot'])
        booking.status = 'confirmed'
        booking.save(update_fields=['status'])
        return booking

    def test_hourly_hotel_delivery_sends_sms_email_and_never_resends_sent_jobs(self):
        from booking.notification_delivery import process_delivery
        booking = self.make_hourly_booking()
        sms_job = booking.notification_deliveries.get(channel='sms', recipient_type='hotel')
        email_job = booking.notification_deliveries.get(channel='email', recipient_type='hotel')
        with patch('booking.booking_services.sms.send_custom_sms', return_value=True) as sms:
            self.assertTrue(process_delivery(sms_job.pk))
            self.assertTrue(process_delivery(sms_job.pk))
        sms.assert_called_once()
        self.assertEqual(sms.call_args.kwargs['phone_no'], '09999999999')
        self.assertIn('Stay: 9 AM – 12 PM / Hourly (3hrs)', sms.call_args.kwargs['message'])
        self.assertNotIn('Check-out:', sms.call_args.kwargs['message'])
        self.assertTrue(process_delivery(email_job.pk))
        self.assertTrue(process_delivery(email_job.pk))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['hotel@example.com'])
        self.assertIn('Stay: 9 AM – 12 PM / Hourly (3hrs)', mail.outbox[0].body)
        sms_job.refresh_from_db(); email_job.refresh_from_db()
        self.assertEqual((sms_job.status, email_job.status), ('sent', 'sent'))

    def test_hourly_hotel_contacts_missing_or_same_as_guest_are_skipped(self):
        from booking.notification_delivery import recipient_for, process_delivery
        from booking.tasks import _send_booking_confirmation_sms, _send_booking_confirmation_email
        booking = self.make_hourly_booking()
        booking.hotel.core_snapshot = {'booking_notification_phone_number': '+959123456789',
            'booking_notification_email': 'GUEST@EXAMPLE.COM'}
        booking.hotel.save(update_fields=['core_snapshot'])
        self.assertEqual(recipient_for(booking, 'sms', 'hotel'), '')
        self.assertEqual(recipient_for(booking, 'email', 'hotel'), '')
        with patch('booking.booking_services.sms.send_custom_sms') as sms:
            self.assertFalse(_send_booking_confirmation_sms(str(booking.pk), 'hotel'))
        sms.assert_not_called()
        self.assertFalse(_send_booking_confirmation_email(str(booking.pk), 'hotel'))
        self.assertEqual(len(mail.outbox), 0)
        for channel in ('sms', 'email'):
            job = booking.notification_deliveries.get(channel=channel, recipient_type='hotel')
            self.assertFalse(process_delivery(job.pk))
            job.refresh_from_db(); self.assertEqual(job.status, 'skipped')
        booking.hotel.core_snapshot = {}; booking.hotel.save(update_fields=['core_snapshot'])
        self.assertEqual(recipient_for(booking, 'sms', 'hotel'), '')
        self.assertEqual(recipient_for(booking, 'email', 'hotel'), '')

    @override_settings(VISIT77_OTA_NOTIFICATION_EMAIL='ops@example.com')
    def test_hourly_does_not_use_ota_only_visit77_email(self):
        from booking.notification_delivery import recipient_for
        booking = self.make_hourly_booking()
        self.assertEqual(recipient_for(booking, 'email', 'visit77'), '')
