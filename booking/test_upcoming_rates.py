from datetime import datetime, time, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from booking.models import Hotel, RoomType, RatePlan, RoomUpcomingRate, RoomSeasonalRate
from booking.room_pricing import apply_due_upcoming_rates, effective_room_amounts
from booking.services import estimate_booking, create_booking, ensure_daily_inventory_for_room_type, ensure_initial_invoice
from booking.serializers import PublicOTARoomTypeCatalogSerializer


@override_settings(BOOKING_ADMIN_API_KEY='key')
class UpcomingRateTests(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(core_business_id=77, name='Hotel', package='ota_pms',
            inventory_mode='room_type_count', timezone='Asia/Yangon')
        self.room = RoomType.objects.create(hotel=self.hotel, core_room_type_id=301, name='Double',
            room_price_setup=True, local_mmk_price=100000, local_usd_price=100,
            foreign_mmk_price=200000, foreign_usd_price=200, room_type_count_inventory=5)
        self.plan = RatePlan.objects.create(room_type=self.room, code='local', name='Local',
            guest_market='local', is_default=True, default_price=100000, base_price=100000, usd_display_price=100)
        self.today = timezone.localdate()
        self.start = self.today + timedelta(days=10)
        self.client = APIClient()
        self.client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='77')
        self.url = f'/api/v1/admin/room-types/{self.room.id}/upcoming-rates/'

    def schedule(self):
        response = self.client.post(self.url, {'start_date': str(self.start + timedelta(days=2)),
            'local_base_price': '150000', 'local_usd_price': '150'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return RoomUpcomingRate.objects.get(pk=response.data['data']['id'])

    def payload(self, nights=6):
        return {'core_business_id': 77, 'check_in': self.start, 'check_out': self.start + timedelta(days=nights),
                'contact_name': 'Guest', 'contact_phone': '0912345', 'guest_market': 'local',
                'rooms': [{'core_room_type_id': 301, 'rate_plan_id': self.plan.id,
                           'quantity': 1, 'adults': 1}]}

    def test_crud_validation_and_business_scope(self):
        self.room.room_price_setup = False
        self.room.save()
        self.assertEqual(self.client.post(self.url, {'start_date': str(self.start), 'local_base_price': 1}, format='json').status_code, 400)
        self.room.room_price_setup = True
        self.room.save()
        for data in ({'start_date': str(self.today), 'local_base_price': 1},
                     {'start_date': str(self.start), 'local_base_price': -1},
                     {'start_date': str(self.start), 'local_base_price': None, 'local_usd_price': None,
                      'foreign_base_price': None, 'foreign_usd_price': None}):
            self.assertEqual(self.client.post(self.url, data, format='json').status_code, 400)
        rate = self.schedule()
        self.assertEqual(rate.foreign_base_price, 200000)
        self.assertEqual(self.client.post(self.url, {'start_date': str(self.start), 'local_base_price': 1}, format='json').status_code, 400)
        detail = self.url + f'{rate.id}/'
        self.assertEqual(self.client.patch(detail, {'local_base_price': 0}, format='json').status_code, 200)
        self.client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='88')
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.credentials(HTTP_X_BOOKING_ADMIN_KEY='key', HTTP_X_BOOKING_BUSINESS_ID='77')
        self.assertEqual(self.client.delete(detail).status_code, 200)
        self.assertFalse(RoomUpcomingRate.objects.exists())

    def test_mixed_stay_estimate_invoice_and_seasonal_override(self):
        rate = self.schedule()
        RoomSeasonalRate.objects.create(room_type=self.room, name='Holiday', start_date=self.start + timedelta(days=5),
            end_date=self.start + timedelta(days=5), local_base_price=150000)
        ensure_daily_inventory_for_room_type(self.room, self.start, days=6)
        estimate = estimate_booking(self.payload())
        rows = [row for row in estimate['summary_items'] if row['type'] == 'room']
        self.assertEqual([row['amount'] for row in rows], [Decimal('200000'), Decimal('450000'), Decimal('150000')])
        self.assertIn('(Current Rate)', rows[0]['label'])
        self.assertIn('(New Rate)', rows[1]['label'])
        self.assertIn('(Seasonal)', rows[2]['label'])
        booking, _ = create_booking(self.payload())
        self.assertEqual(booking.grand_total, estimate['grand_total'])
        self.assertEqual(list(booking.rooms.get().nights.order_by('stay_date').values_list('unit_price', flat=True)),
                         [100000, 100000, 150000, 150000, 150000, 150000])
        invoice = ensure_initial_invoice(booking)
        lines = list(invoice.lines.filter(metadata__line_type='room').order_by('id'))
        self.assertEqual(len(lines), 3)
        self.assertIn('(Current Rate)', lines[0].metadata['display_description'])
        self.assertIn('(New Rate)', lines[1].metadata['display_description'])
        self.assertIn('(Seasonal)', lines[2].metadata['display_description'])
        self.assertIsNone(RoomUpcomingRate.objects.get(pk=rate.pk).applied_at)

    def test_due_promotion_is_idempotent_and_keeps_booking_snapshot(self):
        rate = self.schedule()
        ensure_daily_inventory_for_room_type(self.room, self.start, days=6)
        booking, _ = create_booking(self.payload())
        initial = list(booking.rooms.get().nights.values_list('unit_price', flat=True))
        with patch('booking.room_pricing.room_price_today', return_value=rate.start_date), \
             patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(days=15)):
            self.assertEqual(apply_due_upcoming_rates(), 1)
            self.assertEqual(apply_due_upcoming_rates(), 0)
        self.room.refresh_from_db()
        self.plan.refresh_from_db()
        self.assertEqual(self.room.local_mmk_price, 150000)
        self.assertEqual(self.room.foreign_mmk_price, 200000)
        self.assertEqual(self.plan.base_price, 150000)
        self.assertEqual(self.client.get(self.url).data['data']['upcoming_rates'], [])
        self.assertEqual(list(booking.rooms.get().nights.values_list('unit_price', flat=True)), initial)
        self.assertEqual(effective_room_amounts(self.room, 150000, 150, [], self.start, 'local', 'MMK')[2], Decimal('100000'))
        self.assertEqual(self.client.patch(self.url + f'{rate.id}/', {'local_base_price': 1}, format='json').status_code, 404)

    def test_public_default_price_uses_upcoming_rate_after_effective_date(self):
        rate = self.schedule()
        with patch('booking.serializers.room_price_today', return_value=rate.start_date):
            data = PublicOTARoomTypeCatalogSerializer(self.room).data
        self.assertEqual(data['default_prices']['local']['base_price'], 150000)
        self.assertEqual(data['rate_plans'][0]['base_price'], 150000)
        self.assertEqual(data['rate_plans'][0]['usd_display_price'], 150)

    def test_promotion_uses_hotel_midnight_and_admin_hides_applied_rate(self):
        rate = self.schedule()
        midnight_utc = datetime.combine(rate.start_date, time.min, tzinfo=dt_timezone.utc) - timedelta(hours=6, minutes=30)
        with patch('django.utils.timezone.now', return_value=midnight_utc - timedelta(seconds=1)):
            self.assertEqual(apply_due_upcoming_rates(), 0)
        with patch('django.utils.timezone.now', return_value=midnight_utc):
            response = self.client.get(f'/api/v1/admin/room-types/{self.room.id}/room-price/')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data']['local_base_price'], 150000)
            self.assertEqual(response.data['data']['upcoming_rates'], [])
            detail = self.client.get(f'/api/v1/admin/room-types/{self.room.id}/')
            self.assertEqual(detail.data['data']['upcoming_rates'], [])
        rate.refresh_from_db()
        self.assertIsNotNone(rate.applied_at)

    def test_discount_uses_upcoming_regular_price_and_foreign_keeps_own_prices(self):
        from booking.models import RoomPriceDiscount
        rate = self.schedule()
        discount = RoomPriceDiscount.objects.create(room_type=self.room, timing_mode='scheduled',
            start_date=self.start, end_date=self.start + timedelta(days=10), local_mmk_price=80000)
        values = effective_room_amounts(self.room, Decimal('100000'), Decimal('100'),
            [discount], rate.start_date, 'local', 'MMK')
        self.assertEqual(values, (Decimal('150000'), Decimal('150'), Decimal('80000'), Decimal('150')))
        values = effective_room_amounts(self.room, Decimal('200000'), Decimal('200'),
            [discount], rate.start_date, 'foreign', 'MMK')
        self.assertEqual(values[2:], (Decimal('200000'), Decimal('200')))


    def test_previously_promoted_rate_is_current_when_next_rate_is_pending(self):
        RoomUpcomingRate.objects.create(room_type=self.room,
            start_date=self.today - timedelta(days=1), applied_at=timezone.now(),
            local_base_price=100000, previous_prices={"local_mmk_price": "90000"})
        self.schedule()
        ensure_daily_inventory_for_room_type(self.room, self.start, days=6)
        estimate = estimate_booking(self.payload())
        rows = [row for row in estimate['summary_items'] if row['type'] == 'room']
        self.assertIn('(Current Rate)', rows[0]['desc'])
        self.assertIn('(New Rate)', rows[1]['desc'])
        booking, _ = create_booking(self.payload())
        invoice = ensure_initial_invoice(booking)
        lines = list(invoice.lines.filter(metadata__line_type='room').order_by('id'))
        self.assertIn('(Current Rate)', lines[0].metadata['display_description'])
        self.assertIn('(New Rate)', lines[1].metadata['display_description'])
