from datetime import timedelta
from io import StringIO
from unittest.mock import patch
import uuid

from django.core.management import call_command
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from booking.models import Booking, BookingNotificationDelivery as Delivery, Guest, Hotel
from booking.notification_delivery import dispatch_pending_notifications, ensure_confirmation_jobs, process_delivery, send_channel
from booking.booking_services.sms import PermanentSMSDeliveryError


@override_settings(BOOKING_ADMIN_API_KEY='noti-key', BOOKING_NOTIFICATION_SEND_LEASE_SECONDS=300,
                   BOOKING_NOTIFICATION_RECOVERY_BATCH_SIZE=100, VISIT77_OTA_NOTIFICATION_EMAIL='')
class BookingNotificationDeliveryTests(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(core_business_id=77, name='Hotel')
        self.booking = Booking.objects.create(hotel=self.hotel, reference='NOTI-TEST',
            check_in=timezone.localdate()+timedelta(days=1), check_out=timezone.localdate()+timedelta(days=2),
            contact_name='Guest', contact_email='guest@example.com', contact_phone='09123456789')
        Guest.objects.create(booking=self.booking, name='Guest', email='guest@example.com', phone='09123456789', is_primary=True)
        self.booking.status = Booking.Status.CONFIRMED
        self.booking.save(update_fields=['status'])
        self.job = self.booking.notification_deliveries.get(channel='sms', recipient_type='guest')

    def only(self, job):
        self.booking.notification_deliveries.exclude(pk=job.pk).update(status='skipped', next_attempt_at=None)

    def test_confirmation_persists_pending_intent_without_celery_publication(self):
        self.assertEqual(self.booking.notification_deliveries.filter(status='pending', attempts=0).count(), 5)
        ensure_confirmation_jobs(self.booking)
        self.assertEqual(self.booking.notification_deliveries.count(), 5)
        self.booking.save(update_fields=['status'])
        self.assertEqual(self.booking.notification_deliveries.count(), 5)

    def test_rolled_back_confirmation_has_no_jobs(self):
        booking = Booking.objects.create(hotel=self.hotel, reference='NOTI-ROLLBACK',
            check_in=self.booking.check_in, check_out=self.booking.check_out)
        with transaction.atomic():
            booking.status='confirmed'; booking.save(update_fields=['status'])
            self.assertEqual(booking.notification_deliveries.count(), 5)
            transaction.set_rollback(True)
        self.assertFalse(booking.notification_deliveries.exists())

    @patch('booking.tasks._send_booking_confirmation_sms', return_value=True)
    def test_sent_is_never_sent_again(self, sender):
        self.assertTrue(process_delivery(self.job.pk))
        self.assertTrue(process_delivery(self.job.pk))
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'sent')
        self.assertIsNotNone(self.job.sent_at)
        self.assertEqual(self.job.attempts, 1)
        sender.assert_called_once()

    @patch('booking.tasks._send_booking_confirmation_sms', side_effect=PermanentSMSDeliveryError('Invalid number'))
    @patch('booking.tasks.send_booking_notification_delivery_task.delay')
    def test_invalid_phone_fails_once_and_is_not_retried(self, delay, sender):
        self.only(self.job)
        self.assertFalse(process_delivery(self.job.pk))
        self.assertFalse(process_delivery(self.job.pk))
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'failed')
        self.assertIsNone(self.job.next_attempt_at)
        with patch('booking.notification_delivery.timezone.now', return_value=timezone.now()+timedelta(days=1)):
            dispatch_pending_notifications()
        delay.assert_not_called()
        sender.assert_called_once()

    @patch('booking.tasks._send_booking_confirmation_email', side_effect=OSError('smtp unavailable'))
    @patch('booking.tasks.send_booking_notification_delivery_task.delay')
    def test_any_reported_send_error_is_failed_not_an_automatic_retry(self, delay, sender):
        email = self.booking.notification_deliveries.get(channel='email', recipient_type='guest')
        self.only(email)
        self.assertFalse(process_delivery(email.pk))
        dispatch_pending_notifications()
        email.refresh_from_db()
        self.assertEqual(email.status, 'failed')
        sender.assert_called_once()
        delay.assert_not_called()

    @patch('booking.tasks.send_booking_notification_delivery_task.delay')
    def test_queue_failure_or_dropped_task_stays_pending_and_is_recovered(self, delay):
        self.only(self.job)
        delay.side_effect=OSError('broker offline')
        result=dispatch_pending_notifications()
        self.assertEqual(result['queue_failures'], 1)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'pending')
        self.assertEqual(self.job.attempts, 0)
        delay.side_effect=None
        self.assertEqual(dispatch_pending_notifications()['queued'], 1)
        self.assertEqual(dispatch_pending_notifications()['queued'], 0)
        later=timezone.now()+timedelta(seconds=61)
        with patch('booking.notification_delivery.timezone.now', return_value=later):
            self.assertEqual(dispatch_pending_notifications()['queued'], 1)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'pending')
        self.assertEqual(self.job.attempts, 0)

    @patch('booking.tasks._send_booking_confirmation_sms', return_value=False)
    @patch('booking.tasks.send_booking_notification_delivery_task.delay')
    def test_no_send_and_no_exception_remains_pending_until_next_minute(self, delay, sender):
        self.only(self.job)
        self.assertFalse(process_delivery(self.job.pk))
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'pending')
        self.assertEqual(dispatch_pending_notifications()['queued'], 0)
        later=self.job.next_attempt_at+timedelta(seconds=1)
        with patch('booking.notification_delivery.timezone.now', return_value=later):
            self.assertEqual(dispatch_pending_notifications()['queued'], 1)

    @patch('booking.tasks._send_booking_confirmation_sms')
    def test_overlapping_workers_only_one_can_enter_sender(self, sender):
        def during_send(*args):
            self.assertFalse(process_delivery(self.job.pk))
            return True
        sender.side_effect=during_send
        self.assertTrue(process_delivery(self.job.pk))
        sender.assert_called_once()
        self.job.refresh_from_db()
        self.assertEqual(self.job.attempts, 1)

    @patch('booking.tasks.send_booking_notification_delivery_task.delay')
    def test_crash_during_send_is_unknown_and_not_blindly_resent(self, delay):
        self.only(self.job)
        Delivery.objects.filter(pk=self.job.pk).update(status='sending', lease_token=uuid.uuid4(),
            lease_until=timezone.now()-timedelta(seconds=1))
        self.assertEqual(dispatch_pending_notifications()['unknown'], 1)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'unknown')
        delay.assert_not_called()

    @patch('booking.tasks._send_booking_confirmation_sms')
    @patch('booking.tasks.send_booking_notification_delivery_task.delay')
    def test_late_transport_ack_can_resolve_unknown_without_resending(self, delay, sender):
        self.only(self.job)
        def late(*args):
            Delivery.objects.filter(pk=self.job.pk).update(lease_until=timezone.now()-timedelta(seconds=1))
            dispatch_pending_notifications()
            return True
        sender.side_effect=late
        self.assertTrue(process_delivery(self.job.pk))
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, 'sent')
        sender.assert_called_once()
        delay.assert_not_called()

    @patch('booking.tasks._send_booking_confirmation_sms', return_value=True)
    def test_same_phone_in_different_formats_is_not_sent_twice(self, sender):
        self.hotel.core_snapshot={'booking_notification_phone_number': '+95 9 123456789'}
        self.hotel.save(update_fields=['core_snapshot'])
        self.assertTrue(send_channel(self.booking.pk, 'sms', 'all'))
        sender.assert_called_once()
        self.assertEqual(self.booking.notification_deliveries.get(channel='sms',recipient_type='hotel').status,'skipped')

    @patch('booking.tasks._send_booking_confirmation_sms')
    def test_canceled_booking_is_skipped_before_sender(self, sender):
        Booking.objects.filter(pk=self.booking.pk).update(status='canceled')
        self.assertFalse(process_delivery(self.job.pk))
        sender.assert_not_called()
        self.job.refresh_from_db()
        self.assertEqual(self.job.status,'skipped')

    def test_old_confirmed_booking_is_not_backfilled_on_unrelated_save(self):
        old=Booking.objects.create(hotel=self.hotel,reference='OLD-NOTI',check_in=self.booking.check_in,check_out=self.booking.check_out)
        Booking.objects.filter(pk=old.pk).update(status='confirmed')
        old.refresh_from_db();old.save(update_fields=['amount_paid'])
        self.assertFalse(old.notification_deliveries.exists())
        out=StringIO()
        call_command('recover_booking_notifications',booking_id=str(old.pk),stdout=out)
        self.assertIn('Preview only',out.getvalue())
        self.assertFalse(old.notification_deliveries.exists())

    @patch('booking.tasks.create_and_queue_ota_booking_notification',return_value={})
    @patch('booking.tasks.send_booking_confirmation_sms_task.delay')
    @patch('booking.tasks.send_booking_confirmation_email_task.delay', side_effect=OSError('broker offline'))
    def test_email_queue_failure_does_not_block_sms_queue(self, email_delay, sms_delay, push):
        from booking.tasks import queue_booking_confirmation_notifications
        result=queue_booking_confirmation_notifications(str(self.booking.pk))
        self.assertIsNone(result['guest_email_task_id'])
        self.assertEqual(sms_delay.call_count,2)
        self.assertEqual(self.booking.notification_deliveries.filter(status='pending').count(),5)

    def test_delivery_status_endpoint_is_business_scoped(self):
        client=APIClient()
        path=f'/api/v1/admin/bookings/{self.booking.pk}/notification-deliveries/'
        headers={'HTTP_X_BOOKING_ADMIN_KEY':'noti-key','HTTP_X_BOOKING_BUSINESS_ID':'77'}
        response=client.get(path,**headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['count'],5)
        self.assertEqual(client.get(path).status_code,403)
        self.assertEqual(client.get(path,**dict(headers,HTTP_X_BOOKING_BUSINESS_ID='99')).status_code,404)
