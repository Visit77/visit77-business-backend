from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.utils import timezone
from booking.models import Booking, HourlyNotification, OTABookingNotification
from booking.hourly_services import notify
from booking.tasks import create_and_queue_ota_booking_notification, send_ota_booking_push_task


@override_settings(BOOKING_ADMIN_API_KEY='hourly-key',BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class ConfirmationNotificationsOnlyTests(TestCase):
    def setUp(self):
        from booking.test_hourly import HourlyTests
        HourlyTests.setUp(self)

    def test_hourly_pending_has_no_event_confirmation_is_once_other_events_ignored(self):
        response=self.client.post(self.base+'bookings/',self.payload,format='json',**self.headers)
        self.assertEqual(response.status_code,201,response.data)
        b=Booking.objects.get(pk=response.data['data']['id'])
        self.assertFalse(b.hourly_notifications.exists())
        b.status='confirmed';b.save(update_fields=['status'])
        self.assertEqual(b.hourly_notifications.filter(event='new_booking').count(),1)
        for event in ('payment_received','check_in','check_out','canceled','expired'):
            notify(b,event)
            HourlyNotification.objects.create(booking=b,event=event) # historical events
        notify(b,'new_booking')
        b.save(update_fields=['status'])
        self.assertEqual(b.hourly_notifications.filter(event='new_booking').count(),1)
        for route in ('notifications/','notification-list/'):
            response=self.client.get(self.base+route,**self.headers)
            data=response.data['data']
            rows=data if isinstance(data,list) else data['results']
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]['event'],'new_booking')
        response=self.client.get(self.base+'notification-list/',**self.headers)
        self.assertEqual(response.data['data']['unread_count'],1)
        b.status='checked_in';b.save(update_fields=['status'])
        self.assertEqual(self.client.get(self.base+'notification-list/',**self.headers).data['data']['count'],1)
        b.status='canceled';b.save(update_fields=['status'])
        self.assertEqual(self.client.get(self.base+'notification-list/',**self.headers).data['data']['count'],0)

    @patch('booking.tasks.send_ota_booking_push_task.delay')
    def test_ota_only_new_confirmed_notifications_are_created_and_listed(self,delay):
        b=Booking.objects.create(hotel=self.hotel,source='ota',reference='OTA-NOTI',
            status='pending_payment',check_in=self.day,check_out=self.day+timedelta(days=1))
        self.assertTrue(create_and_queue_ota_booking_notification(b.pk,'new')['skipped'])
        b.status='confirmed';b.save(update_fields=['status'])
        for event in ('updated','cancelled'):
            self.assertTrue(create_and_queue_ota_booking_notification(b.pk,event)['skipped'])
            OTABookingNotification.objects.create(hotel=self.hotel,booking=b,event_type=event,body='Legacy',payload={})
        create_and_queue_ota_booking_notification(b.pk,'new')
        delay.assert_called_once()
        response=self.client.get('/api/v1/admin/ota-notifications/',**self.headers)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(len(response.data['data']['results']),1)
        self.assertEqual(response.data['data']['unread_count'],1)

    @patch('booking.tasks.CoreClient')
    def test_old_updated_push_job_is_not_sent(self,core):
        b=Booking.objects.create(hotel=self.hotel,source='ota',reference='OLD-PUSH',
            status='confirmed',check_in=self.day,check_out=self.day+timedelta(days=1))
        notification=OTABookingNotification.objects.create(hotel=self.hotel,booking=b,
            event_type='updated',body='Legacy',payload={})
        self.assertTrue(send_ota_booking_push_task(notification.pk)['skipped'])
        core.assert_not_called()
