from datetime import timedelta
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from booking.integrations.core import sync_business_from_core
from booking.models import Booking, DailyRate, Hotel, RatePlan, RoomPriceDiscount, RoomType
from booking.room_pricing_serializers import PRICE_FIELDS, RoomPriceDiscountSerializer, RoomPriceSetupSerializer
from booking.services import _rate_amounts, availability_for_hotel, create_booking, ensure_daily_inventory_for_room_type, estimate_booking


class RoomPricingTests(TestCase):
    def setUp(self):
        self.hotel = Hotel.objects.create(core_business_id=77, name="Hotel", package="ota_pms", inventory_mode="room_type_count")
        self.room_type = RoomType.objects.create(hotel=self.hotel, core_room_type_id=301, name="Room", default_inventory=5,
            room_type_count_inventory=5, room_price_setup=True, local_mmk_price=100000,
            local_usd_price=100, foreign_mmk_price=200000, foreign_usd_price=200)
        self.plan = RatePlan.objects.create(room_type=self.room_type, code="local", name="Local", guest_market="local",
            is_default=True, default_price=100000, usd_display_price=100)
        self.start = timezone.localdate() + timedelta(days=10)
        self.end = self.start + timedelta(days=2)
        self.payload = {"core_business_id": 77, "check_in": self.start, "check_out": self.end,
            "contact_name": "Guest", "contact_phone": "091111111", "guest_market": "local",
            "rooms": [{"core_room_type_id": 301, "rate_plan_id": self.plan.id, "quantity": 1, "adults": 1, "children": 0, "extra_beds": 0}]}

    @patch("booking.views.CoreClient.post", return_value={"checkout_type": "form_post"})
    def test_mmk_rounds_only_payable_total_and_sends_same_amount_to_aya(self, core_post):
        self.plan.base_price = self.plan.default_price = Decimal("134.50")
        self.plan.save(update_fields=["base_price", "default_price"])
        estimate = estimate_booking(self.payload)
        self.assertEqual(estimate["grand_total"], Decimal("269"))
        self.hotel.ota_invoice_charges = {
            "taxes": [{"title": "Tax", "mode": "percentage", "value": "5"}],
            "service_charges": [{"title": "Service", "mode": "fixed", "value": "0.12"}],
        }
        self.hotel.save(update_fields=["ota_invoice_charges"])
        # 269.00 room + 13.45 tax + 0.24 service = 282.69 before rounding.
        estimate = estimate_booking(self.payload)
        self.assertEqual(estimate["room_total"], Decimal("269.00"))
        self.assertEqual(estimate["tax_total"], Decimal("13.45"))
        self.assertEqual(estimate["service_charge_total"], Decimal("0.24"))
        self.assertEqual(estimate["grand_total"], Decimal("283"))

        booking, _ = create_booking(self.payload)
        invoice = booking.invoices.get()
        self.assertEqual(booking.grand_total, invoice.total)
        self.assertEqual(invoice.total, estimate["grand_total"])
        self.assertEqual(invoice.lines.get(metadata__line_type="rounding").total, Decimal("0.31"))
        response = APIClient().post(
            f"/api/v1/public/bookings/{booking.public_token}/aya-payment/", {}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(core_post.call_args.args[1]["amount"], 283)

    def test_close_legacy_mmk_invoice_only_when_payment_covers_rounded_total(self):
        from io import StringIO

        from django.core.management import call_command

        from booking.models import Invoice
        from booking.services import record_payment

        for total, should_close in (("134.34", True), ("134.50", False)):
            with self.subTest(total=total):
                booking, _ = create_booking(self.payload)
                invoice = booking.invoices.get()
                invoice.lines.all().delete()
                invoice.lines.create(description="Legacy charge", quantity=1, unit_price=Decimal(total), total=Decimal(total))
                invoice.subtotal = invoice.total = booking.grand_total = Decimal(total)
                invoice.save(update_fields=["subtotal", "total"])
                booking.save(update_fields=["grand_total"])
                payment = record_payment(booking, {"provider": "cash", "amount": Decimal("134")})

                call_command("close_mmk_rounding_invoices", invoice_id=invoice.id, stdout=StringIO())
                invoice.refresh_from_db()
                self.assertEqual(invoice.status, Invoice.Status.PARTIALLY_PAID)
                self.assertEqual(invoice.total, Decimal(total))

                for _ in range(2):
                    call_command("close_mmk_rounding_invoices", invoice_id=invoice.id, apply=True, stdout=StringIO())
                invoice.refresh_from_db()
                booking.refresh_from_db()
                payment.refresh_from_db()
                self.assertEqual(payment.amount, Decimal("134"))
                self.assertEqual(booking.grand_total, invoice.total)
                self.assertEqual(invoice.status, Invoice.Status.PAID if should_close else Invoice.Status.PARTIALLY_PAID)
                self.assertEqual(invoice.lines.filter(metadata__line_type="rounding").count(), int(should_close))
                self.assertEqual(invoice.balance, Decimal("0") if should_close else Decimal("0.50"))

    def discount(self, **changes):
        data = {"timing_mode": "scheduled", "start_date": self.start, "end_date": self.start,
                "local_base_price": "80000", **{key.replace("_mmk_", "_base_"): value for key, value in changes.items()}}
        serializer = RoomPriceDiscountSerializer(data=data, context={"room_type": self.room_type})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        return serializer.save()

    @override_settings(BOOKING_ADMIN_API_KEY='key')
    def test_extra_bed_price_set_up_reflects_configured_rates(self):
        url = f'/api/v1/admin/room-types/{self.room_type.id}/extra-bed-price/'
        client = self.admin_client()
        self.assertFalse(client.get(url).data['data']['extra_bed_price_set_up'])
        response = client.put(url, {'extra_bed_local_base_price': '0'}, format='json')
        self.assertTrue(response.data['data']['extra_bed_price_set_up'])
        detail = client.get(f'/api/v1/admin/room-types/{self.room_type.id}/')
        self.assertTrue(detail.data['data']['extra_bed_price_set_up'])
        response = client.put(url, {'extra_bed_local_base_price': None}, format='json')
        self.assertFalse(response.data['data']['extra_bed_price_set_up'])

    @override_settings(BOOKING_ADMIN_API_KEY='key')
    def test_extra_bed_price_setup_and_scoping(self):
        url = f'/api/v1/admin/room-types/{self.room_type.id}/extra-bed-price/'
        response = self.admin_client().put(url, {
            'extra_bed_local_base_price': '20000', 'extra_bed_local_usd_price': '10',
            'extra_bed_foreign_base_price': '40000', 'extra_bed_foreign_usd_price': '20',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['base_currency'], 'MMK')
        self.assertEqual(response.data['data']['local_base_price'], 20000)
        response = self.admin_client().patch(url, {'extra_bed_foreign_base_price': None}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data['data']['foreign_base_price'])
        self.room_type.refresh_from_db()
        self.assertEqual(self.room_type.extra_bed_foreign_usd_price, 20)
        response = self.admin_client().get(url)
        self.assertEqual(response.data['data']['local_base_price'], 20000)
        self.assertEqual(response.data['data']['local_usd_price'], 10)
        self.assertFalse(any((key.startswith('extra_bed_') and key != 'extra_bed_price_set_up') or '_mmk_' in key for key in response.data['data']))
        self.assertEqual(self.room_type.local_mmk_price, 100000)
        response = self.admin_client().patch(url, {
            'local_base_price': '0.0',
            'local_usd_price': '123',
            'extra_bed_local_base_price': '7000.0',
            'extra_bed_local_usd_price': '0.0',
            'extra_bed_foreign_usd_price': '100.0',
        }, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['local_base_price'], 7000)
        self.assertEqual(response.data['data']['local_usd_price'], 0)
        self.assertEqual(response.data['data']['foreign_usd_price'], 100)
        self.assertIsNone(response.data['data']['foreign_base_price'])
        for method in (self.admin_client().put, self.admin_client().patch):
            ignored = method(url, {'local_base_price': '1', 'foreign_usd_price': '-1'}, format='json')
            self.assertEqual(ignored.status_code, 200, ignored.data)
            self.assertEqual(ignored.data['data']['local_base_price'], 7000)
            self.assertEqual(ignored.data['data']['foreign_usd_price'], 100)
        self.assertEqual(self.admin_client().patch(url, {'extra_bed_local_mmk_price': 1}, format='json').status_code, 400)
        response = self.admin_client().put(url, {'extra_bed_foreign_base_price': 0}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data['data']['local_base_price'])
        self.assertIsNone(response.data['data']['local_usd_price'])
        self.assertEqual(response.data['data']['foreign_base_price'], 0)
        self.assertIsNone(response.data['data']['foreign_usd_price'])
        self.assertEqual(self.admin_client('999').patch(url, {'extra_bed_local_base_price': 1}, format='json').status_code, 404)
        self.assertEqual(self.admin_client().patch(url, {'extra_bed_local_base_price': -1}, format='json').status_code, 400)
        self.room_type.room_price_setup = False
        self.room_type.save()
        self.assertEqual(self.admin_client().patch(url, {'extra_bed_local_base_price': 1}, format='json').status_code, 400)

    def test_extra_bed_setup_flag_per_market_in_all_room_type_plans(self):
        from booking.serializers import RatePlanSerializer, PublicOTARoomTypeCatalogSerializer
        self.room_type.extra_bed_local_mmk_price = Decimal('0')
        self.room_type.save()
        foreign = RatePlan.objects.create(
            room_type=self.room_type, code='foreign', name='Foreign', guest_market='foreign',
            is_default=True, default_price=200000,
        )
        for plan, expected in ((self.plan, True), (foreign, False)):
            with self.subTest(market=plan.guest_market):
                self.assertEqual(RatePlanSerializer(plan).data['extra_bed_price_set_up'], expected)
                catalog = PublicOTARoomTypeCatalogSerializer(
                    self.room_type, context={'guest_market': plan.guest_market},
                ).data
                self.assertEqual(catalog['rate_plans'][0]['extra_bed_price_set_up'], expected)
                ensure_daily_inventory_for_room_type(self.room_type, self.start, days=2)
                available = availability_for_hotel(
                    self.hotel, self.start, self.end, guest_market=plan.guest_market,
                )
                self.assertEqual(available[0]['rate_plans'][0]['extra_bed_price_set_up'], expected)

    def test_estimate_summary_descriptions_include_quantity_and_duration(self):
        self.room_type.max_occupancy = 3
        self.room_type.breakfast_plan_type = RoomType.BreakfastPlanType.CUSTOM_PRICE
        self.room_type.breakfast_custom_local_base_price = Decimal('1000')
        self.room_type.save()
        self.payload['rooms'][0].update(quantity=2, adults=3, children=1, breakfast_selected=True)
        ensure_daily_inventory_for_room_type(self.room_type, self.start, days=2)
        result = estimate_booking(self.payload)
        rows = {item['type']: item for item in result['summary_items']}
        self.assertEqual(rows['room']['desc'], '2 x 2 Nights (Room)')
        self.assertEqual(rows['breakfast']['desc'], '4 x 2 Days (Breakfast)')
        self.assertEqual(rows['room']['label'], rows['room']['desc'])
        self.assertEqual(rows['breakfast']['label'], rows['breakfast']['desc'])
        self.assertEqual(result['breakfast_total'], Decimal('8000'))
        booking, _ = create_booking(self.payload)
        self.assertEqual(booking.rooms.get().breakfast_total, Decimal('8000'))
        self.assertEqual(booking.rooms.get().breakfast_snapshot['quantity'], 4)
        from booking.services import ensure_initial_invoice
        invoice = ensure_initial_invoice(booking)
        line = invoice.lines.get(metadata__line_type='breakfast')
        self.assertEqual(line.quantity, 4)
        self.assertEqual(line.total, Decimal('8000'))

    def test_public_catalog_hotel_policy_shells_are_null(self):
        from booking.serializers import PublicHotelSerializer, PublicOTARoomTypeCatalogSerializer
        self.hotel.core_snapshot = {'hotel_policies': [
            {'policy_type': 'child', 'is_configured': False, 'config': {}, 'description': 'Old notes'},
            {'policy_type': 'pet', 'is_configured': True, 'is_active': True,
             'title': 'Pet Policy', 'config': {'choice': 'not_allowed'}},
            {'policy_type': 'smoking', 'is_configured': True, 'is_active': False,
             'config': {'choice': 'non_smoking_property'}},
            {'policy_type': 'general_description', 'is_configured': True,
             'config': {'description': 'Welcome to our hotel.'}},
        ]}
        self.hotel.save(update_fields=['core_snapshot'])
        hotel = PublicHotelSerializer(self.hotel).data['hotel_policies']
        room = PublicOTARoomTypeCatalogSerializer(self.room_type).data['hotel_policies']
        self.assertEqual(hotel, room)
        ensure_daily_inventory_for_room_type(self.room_type, self.start, days=2)
        available = availability_for_hotel(self.hotel, self.start, self.end, guest_market='local')
        self.assertEqual(available[0]['hotel_policies'], hotel)
        self.assertIsNone(room['check_in_out'])
        self.assertIsNone(room['child'])
        self.assertIsNone(room['smoking'])
        self.assertEqual(room['pet']['config']['choice'], 'not_allowed')
        self.assertEqual(room['general_description']['config']['description'], 'Welcome to our hotel.')

    def test_default_prices_include_each_markets_full_plan_payload(self):
        from booking.serializers import PublicOTARoomTypeCatalogSerializer
        self.room_type.extra_bed_local_mmk_price = Decimal('5000')
        foreign = RatePlan.objects.create(
            room_type=self.room_type, code='foreign', name='Foreign', guest_market='foreign',
            is_default=True, default_price=200000,
        )
        serializer = PublicOTARoomTypeCatalogSerializer(
            self.room_type, context={'guest_market': 'foreign', 'display_currency': 'USD'},
        )
        prices = serializer.data['default_prices']
        for market, plan in (('local', self.plan), ('foreign', foreign)):
            expected = serializer._plan_payload(self.room_type, plan, market=market)
            self.assertTrue(set(expected).issubset(prices[market]))
            self.assertEqual(prices[market]['id'], plan.id)
            self.assertEqual(prices[market]['guest_market'], market)
        self.assertTrue(prices['local']['extra_bed_price_set_up'])
        self.assertFalse(prices['foreign']['extra_bed_price_set_up'])
        self.assertEqual(prices['local']['base_price'], Decimal('100000'))
        self.assertEqual(len(serializer.data['rate_plans']), 1)

    def test_common_guest_breakfast_is_not_charged_for_each_room_type(self):
        self.room_type.max_occupancy = 2
        self.room_type.breakfast_plan_type = RoomType.BreakfastPlanType.CUSTOM_PRICE
        self.room_type.breakfast_custom_local_base_price = Decimal('1000')
        self.room_type.save()
        other = RoomType.objects.create(
            hotel=self.hotel, core_room_type_id=302, name='Family', max_occupancy=3,
            room_price_setup=True, room_type_count_inventory=5,
            breakfast_plan_type=RoomType.BreakfastPlanType.CUSTOM_PRICE,
            breakfast_custom_local_base_price=Decimal('2000'),
        )
        other_plan = RatePlan.objects.create(room_type=other, code='family', name='Family',
            guest_market='local', default_price=200000)
        self.payload.update(adults=3, children=1)
        self.payload['rooms'][0].update(breakfast_selected=True)
        self.payload['rooms'].append({'core_room_type_id': 302, 'rate_plan_id': other_plan.id,
            'quantity': 1, 'breakfast_selected': True})
        for room in (self.room_type, other):
            ensure_daily_inventory_for_room_type(room, self.start, days=2)
        estimate = estimate_booking(self.payload)
        self.assertEqual(estimate['breakfast_total'], Decimal('12000'))
        self.assertEqual(estimate['breakfast_summary_text'], 'Breakfast (4 x 2 Days)')
        self.assertEqual(estimate['summary_text'], '2 Rooms x 2 Nights')
        booking, _ = create_booking(self.payload)
        self.assertEqual(sum(room.breakfast_total for room in booking.rooms.all()), Decimal('12000'))
        self.assertEqual(booking.grand_total, estimate['grand_total'])
        self.assertEqual([room.breakfast_snapshot['quantity'] for room in booking.rooms.order_by('id')], [2, 2])

    def test_foreign_default_prices_are_complete_without_active_foreign_plan(self):
        from booking.serializers import PublicOTARoomTypeCatalogSerializer
        self.room_type.foreign_mmk_price = None
        self.room_type.extra_bed_local_mmk_price = Decimal('5000')
        serializer = PublicOTARoomTypeCatalogSerializer(self.room_type)
        prices = serializer.data['default_prices']
        self.assertEqual(set(prices['local']), set(prices['foreign']))
        self.assertIsNone(prices['foreign']['id'])
        self.assertIsNone(prices['foreign']['base_price'])
        self.assertFalse(prices['foreign']['extra_bed_price_set_up'])
        foreign = RatePlan.objects.create(
            room_type=self.room_type, code='foreign-inactive', name='Foreign', guest_market='foreign',
            is_default=True, is_active=False, default_price=0, breakfast_included=True,
        )
        serializer = PublicOTARoomTypeCatalogSerializer(self.room_type)
        prices = serializer.data['default_prices']
        self.assertEqual(set(prices['local']), set(prices['foreign']))
        self.assertEqual(prices['foreign']['id'], foreign.id)
        self.assertTrue(prices['foreign']['breakfast_included'])
        self.assertIsNone(prices['foreign']['base_price'])
        self.assertEqual([plan['guest_market'] for plan in serializer.data['rate_plans']], ['local'])

    @override_settings(BOOKING_ADMIN_API_KEY='key')
    def test_ota_selection_hides_room_types_without_price_setup_in_both_modes(self):
        from booking.models import PhysicalRoom
        unpriced = RoomType.objects.create(
            hotel=self.hotel, core_room_type_id=303, name='Unpriced',
            room_type_count_inventory=5, room_price_setup=False,
        )
        for index, room_type in enumerate((self.room_type, unpriced)):
            PhysicalRoom.objects.create(hotel=self.hotel, room_type=room_type,
                core_physical_room_id=800 + index, room_number=str(index), is_active=True)
        for mode in (Hotel.InventoryMode.ROOM_TYPE_COUNT, Hotel.InventoryMode.PHYSICAL_ROOM):
            self.hotel.inventory_mode = mode
            self.hotel.save(update_fields=['inventory_mode'])
            response = self.admin_client().get('/api/v1/admin/ota-rooms/selection/',
                {'include_unselected': 'true'})
            self.assertEqual(response.status_code, 200, response.data)
            groups = response.data['data']['room_types']
            self.assertEqual(len(groups), 1, groups)
            self.assertNotIn('Unpriced', str(groups))

    @override_settings(BOOKING_INVENTORY_WINDOW_DAYS=2)
    def test_core_policy_sync_exposes_legacy_config_and_clears_empty_policy(self):
        from booking.serializers import PublicHotelSerializer, PublicOTARoomTypeCatalogSerializer
        policy = {'policy_type': 'child', 'title': 'Child Policy', 'is_active': True,
                  'is_configured': False, 'config': {'rules': [
                      {'age_from': 0, 'age_to': 4, 'charge_type': 'free'},
                  ]}}
        class Client:
            def provisioning_bundle(client, business_id):
                return {'business': {'id': business_id, 'name': 'Hotel'},
                        'access': {'status': 'active', 'package': 'ota_pms'},
                        'hotel_policies': [policy], 'room_types': [{'id': 301, 'name': 'Room'}]}
        for configured in (True, False):
            with self.subTest(configured=configured):
                if not configured:
                    policy['config'] = {}
                    policy['description'] = 'Old notes'
                sync_business_from_core(77, client=Client())
                self.hotel.refresh_from_db()
                self.room_type.refresh_from_db()
                for payload in (PublicHotelSerializer(self.hotel).data,
                                PublicOTARoomTypeCatalogSerializer(self.room_type).data):
                    child = payload['hotel_policies']['child']
                    if configured:
                        self.assertEqual(child['config'], policy['config'])
                    else:
                        self.assertIsNone(child)

    @override_settings(BOOKING_ADMIN_API_KEY='key')
    def test_ota_records_sort_by_check_in_and_show_date_status_in_hotel_timezone(self):
        from datetime import datetime, timezone as dt_timezone
        from booking.models import BookingRoom
        instant = datetime(2026, 11, 30, 18, 0, tzinfo=dt_timezone.utc)
        self.hotel.timezone = 'Asia/Yangon'
        self.hotel.save(update_fields=['timezone'])
        today = instant.date() + timedelta(days=1)
        for mode in (Hotel.InventoryMode.ROOM_TYPE_COUNT, Hotel.InventoryMode.PHYSICAL_ROOM):
            self.hotel.inventory_mode = mode
            self.hotel.save(update_fields=['inventory_mode'])
            for index, (offset, nights) in enumerate(((0, 2), (3, 2), (-2, 2), (-1, 3))):
                booking = Booking.objects.create(hotel=self.hotel, reference=f'{mode}-{index}',
                    source=Booking.Source.OTA, inventory_mode=mode, status=Booking.Status.CONFIRMED,
                    check_in=today + timedelta(days=offset), check_out=today + timedelta(days=offset+nights),
                    contact_name='Guest', contact_phone='0912345')
                BookingRoom.objects.create(booking=booking, room_type=self.room_type,
                    rate_plan=self.plan, quantity=1, total=1000)
            with patch('django.utils.timezone.now', return_value=instant):
                response = self.admin_client().get('/api/v1/admin/ota-records/')
            self.assertEqual(response.status_code, 200, response.data)
            data = response.data['data']
            self.assertEqual(data['ordering'], '-check_in')
            self.assertEqual([row['check_in_date_status'] for row in data['rooms']],
                             ['upcoming', 'active', 'active', 'past'])
            self.assertEqual([row['check_in_date_color'] for row in data['rooms']],
                             ['yellow', 'blue', 'blue', 'grey'])
            self.assertTrue(all(row['booking_status'] == 'confirmed' for row in data['rooms']))

    @override_settings(BOOKING_ADMIN_API_KEY='key')
    def test_ota_record_creation_labels_use_hotel_calendar_dates(self):
        from datetime import datetime, timezone as dt_timezone
        from booking.models import BookingRoom
        instant = datetime(2026, 11, 30, 18, 0, tzinfo=dt_timezone.utc)
        self.hotel.timezone = 'Asia/Yangon'
        self.hotel.save(update_fields=['timezone'])
        cases = [
            ('today', datetime(2026, 11, 30, 17, 40, tzinfo=dt_timezone.utc), 0, 'Today', '00:10'),
            ('yesterday', datetime(2026, 11, 30, 16, 0, tzinfo=dt_timezone.utc), 1, 'Yesterday', '22:30'),
            ('older', datetime(2026, 11, 29, 16, 0, tzinfo=dt_timezone.utc), 2, '2 days ago', '22:30'),
        ]
        for ref, created, days, label, clock in cases:
            booking = Booking.objects.create(hotel=self.hotel, reference=ref,
                source=Booking.Source.OTA, inventory_mode=self.hotel.inventory_mode,
                status=Booking.Status.CONFIRMED, check_in=self.start, check_out=self.end,
                contact_name='Guest', contact_phone='0912345')
            Booking.objects.filter(pk=booking.pk).update(created_at=created)
            BookingRoom.objects.create(booking=booking, room_type=self.room_type,
                rate_plan=self.plan, quantity=1, total=1000)
        with patch('django.utils.timezone.now', return_value=instant):
            response = self.admin_client().get('/api/v1/admin/ota-records/')
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual(data['timezone'], 'Asia/Yangon')
        rows = {row['booking_reference']: row for row in data['rooms']}
        for ref, created, days, label, clock in cases:
            self.assertEqual(rows[ref]['created_days_ago'], days)
            self.assertEqual(rows[ref]['created_at_label'], label)
            self.assertEqual(rows[ref]['created_time'], clock)

    @override_settings(BOOKING_ADMIN_API_KEY='key')
    def test_ota_record_optional_limit_offset_pagination(self):
        from booking.models import BookingRoom
        for index in range(5):
            booking = Booking.objects.create(hotel=self.hotel, reference=f'page-{index}',
                source=Booking.Source.OTA, inventory_mode=self.hotel.inventory_mode,
                status=Booking.Status.CONFIRMED,
                check_in=self.start + timedelta(days=index), check_out=self.end + timedelta(days=index),
                contact_name='Guest', contact_phone='0912345')
            BookingRoom.objects.create(booking=booking, room_type=self.room_type,
                rate_plan=self.plan, quantity=1, total=1000)
        client = self.admin_client()
        url = '/api/v1/admin/ota-records/'
        data = client.get(url).data['data']
        self.assertEqual(data['count'], 5)
        self.assertEqual(len(data['rooms']), 5)
        self.assertIsNone(data['limit'])
        self.assertFalse(data['has_next'])
        data = client.get(url, {'limit': 2, 'offset': 2}).data['data']
        self.assertEqual(data['count'], 5)
        self.assertEqual(data['returned_count'], 2)
        self.assertEqual(data['total_pages'], 3)
        self.assertTrue(data['has_next'])
        self.assertTrue(data['has_previous'])
        self.assertEqual([r['booking_reference'] for r in data['rooms']], ['page-2', 'page-1'])
        self.assertEqual(len(client.get(url, {'limit': 2}).data['data']['rooms']), 2)
        self.assertEqual(client.get(url, {'offset': 1}).data['data']['limit'], 20)
        self.assertEqual(client.get(url, {'limit': 2, 'offset': 4}).data['data']['rooms'], [])
        for params in ({'limit': 0}, {'limit': -1}, {'offset': 0}, {'offset': -1},
                       {'limit': 'abc'}, {'offset': '1.5'}):
            self.assertEqual(client.get(url, params).status_code, 400)

    def test_extra_bed_markets_are_independent_and_preserve_zero(self):
        from booking.room_pricing import extra_bed_amounts, extra_bed_price_payload
        self.room_type.extra_bed_local_mmk_price = Decimal('20000')
        self.room_type.extra_bed_local_usd_price = Decimal('10')
        self.assertEqual(extra_bed_amounts(self.room_type, 'foreign'), (Decimal('0'), None))
        self.room_type.extra_bed_local_usd_price = None
        self.room_type.extra_bed_foreign_usd_price = Decimal('20')
        self.assertEqual(extra_bed_amounts(self.room_type, 'foreign'), (Decimal('0'), Decimal('20')))
        self.assertEqual(extra_bed_price_payload(self.room_type, 'local', 'USD')['display_currency'], 'MMK')
        self.room_type.extra_bed_foreign_mmk_price = Decimal('0')
        self.assertEqual(extra_bed_amounts(self.room_type, 'foreign')[0], 0)
        self.room_type.extra_bed_local_mmk_price = None
        self.assertEqual(extra_bed_amounts(self.room_type, 'local'), (Decimal('0'), None))

    def test_extra_bed_estimate_booking_and_invoice_use_room_type_price(self):
        self.room_type.extra_bed_local_mmk_price = Decimal('20000')
        self.room_type.extra_bed_local_usd_price = Decimal('10')
        self.payload['display_currency'] = 'USD'
        self.room_type.core_snapshot = {'extra_bed_available': True, 'extra_bed_quantity': 2}
        self.room_type.save()
        self.plan.extra_bed_base_price = 999
        self.plan.save()
        self.payload['rooms'][0]['extra_beds'] = 2
        ensure_daily_inventory_for_room_type(self.room_type, self.start, days=2)
        estimate = estimate_booking(self.payload)
        row = next(item for item in estimate['summary_items'] if item['type'] == 'extra_bed')
        self.assertEqual(row['amount'], Decimal('80000'))
        self.assertEqual(row['display_amount'], Decimal('80000'))
        self.assertEqual(row['display_currency'], 'MMK')
        booking, _ = create_booking(self.payload)
        room = booking.rooms.first()
        self.assertEqual(room.rate_plan_snapshot['extra_bed_base_price'], '20000.00')
        self.assertEqual(sum(n.extra_bed_total for n in room.nights.all()), Decimal('80000'))
        from booking.services import ensure_initial_invoice
        invoice = ensure_initial_invoice(booking)
        self.assertEqual(sum(line.total for line in invoice.lines.all() if line.metadata.get('line_type') == 'extra_bed'), Decimal('80000'))

    def test_extra_bed_migration_backfills_existing_default_rates(self):
        migration = import_module('booking.migrations.0078_room_type_extra_bed_prices')
        self.plan.extra_bed_base_price = 20000
        self.plan.extra_bed_usd_display_price = 10
        self.plan.save()
        migration.backfill_extra_bed_prices(apps, SimpleNamespace(connection=connection))
        self.room_type.refresh_from_db()
        self.assertEqual(self.room_type.extra_bed_local_mmk_price, 20000)
        self.assertEqual(self.room_type.extra_bed_local_usd_price, 10)

    def test_extra_bed_public_catalog_and_availability_label_fallback_currency(self):
        self.room_type.extra_bed_local_mmk_price = 20000
        self.room_type.save()
        room = self.guest_availability(currency='USD')
        self.assertEqual(room['default_price']['display_currency'], 'USD')
        self.assertEqual(room['extra_bed_price']['display_currency'], 'MMK')
        self.assertEqual(room['extra_bed_price']['display_price'], 20000)
        response = APIClient().get('/api/v1/public/room-types/', {
            'business_id': 77, 'guest_market': 'local', 'display_currency': 'USD',
        })
        plan = response.data['data']['room_types'][0]['rate_plans'][0]
        self.assertEqual(plan['extra_bed_display_currency'], 'MMK')
        self.assertEqual(plan['extra_bed_display_price'], 20000)

    def test_alternate_currency_only_extra_bed_cannot_silently_become_free(self):
        from booking.room_pricing import validate_extra_bed_settlement
        self.room_type.extra_bed_local_usd_price = Decimal('10')
        with self.assertRaises(ValidationError):
            validate_extra_bed_settlement(self.room_type, 'local', 1)
        validate_extra_bed_settlement(self.room_type, 'local', 0)

    def test_usd_base_hotel_cannot_charge_an_mmk_extra_bed_as_usd(self):
        from booking.room_pricing import extra_bed_price_payload, validate_extra_bed_settlement
        self.hotel.base_currency = 'USD'
        self.room_type.extra_bed_local_mmk_price = Decimal('20000')
        self.room_type.extra_bed_local_usd_price = Decimal('10')
        price = extra_bed_price_payload(self.room_type, 'local', 'USD')
        self.assertEqual(price['base_currency'], 'MMK')
        self.assertEqual(price['base_price'], Decimal('20000'))
        self.assertEqual(price['usd_display_price'], Decimal('10'))
        with self.assertRaises(ValidationError):
            validate_extra_bed_settlement(self.room_type, 'local', 1)

    def test_all_four_prices_store_calculated_percentage(self):
        discount = self.discount(local_usd_price="80", foreign_mmk_price="160000", foreign_usd_price="160")
        discount.refresh_from_db()
        for field in PRICE_FIELDS:
            self.assertEqual(getattr(discount, field.replace("_price", "_percentage")), Decimal("20"))

    def test_manual_starts_today_ignores_dates_and_can_end(self):
        discount = self.discount(timing_mode="manual", start_date=self.end, end_date=self.end)
        self.assertEqual(discount.start_date, timezone.localdate())
        self.assertIsNone(discount.end_date)
        self.assertEqual(RoomPriceDiscountSerializer(discount).data["status"], "active")
        discount.ended_at = timezone.now()
        discount.save()
        self.assertEqual(RoomPriceDiscountSerializer(discount).data["status"], "ended")

    def test_discount_requires_one_valid_price_and_scheduled_dates(self):
        for data in (
            {"timing_mode": "manual"},
            {"timing_mode": "manual", "local_base_price": "100000"},
            {"timing_mode": "manual", "local_base_price": "-1"},
            {"timing_mode": "scheduled", "local_base_price": "80000"},
            {"timing_mode": "scheduled", "local_base_price": "80000", "start_date": self.end, "end_date": self.start},
        ):
            with self.subTest(data=data):
                serializer = RoomPriceDiscountSerializer(data=data, context={"room_type": self.room_type})
                self.assertFalse(serializer.is_valid())
        self.room_type.room_price_setup = False
        serializer = RoomPriceDiscountSerializer(data={"timing_mode": "manual", "local_base_price": "80000"}, context={"room_type": self.room_type})
        self.assertFalse(serializer.is_valid())

    def test_discount_accepts_zero_for_a_zero_normal_price(self):
        self.room_type.local_usd_price = Decimal("0")
        serializer = RoomPriceDiscountSerializer(
            data={"timing_mode": "manual", "local_base_price": "100", "local_usd_price": "0.0"},
            context={"room_type": self.room_type},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        discount = serializer.save()
        self.assertEqual(discount.local_usd_price, Decimal("0"))
        self.assertIsNone(discount.local_usd_percentage)

        serializer = RoomPriceDiscountSerializer(
            discount, data={"local_usd_price": "0.0"}, partial=True,
            context={"room_type": self.room_type},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIsNone(serializer.save().local_usd_percentage)

    def test_discount_ignores_zero_placeholders_for_unconfigured_prices(self):
        self.room_type.local_usd_price = None
        self.room_type.foreign_mmk_price = None
        self.room_type.foreign_usd_price = None
        discount = self.discount()
        serializer = RoomPriceDiscountSerializer(
            discount,
            data={"local_base_price": "100", "local_usd_price": "0.0",
                  "foreign_base_price": "0.0", "foreign_usd_price": "0.0"},
            partial=True,
            context={"room_type": self.room_type},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        discount = serializer.save()
        self.assertEqual(discount.local_mmk_price, Decimal("100"))
        self.assertIsNone(discount.local_usd_price)
        self.assertIsNone(discount.local_usd_percentage)
        self.assertIsNone(discount.foreign_mmk_price)
        self.assertIsNone(discount.foreign_usd_price)

    def test_each_currency_can_be_the_only_supplied_discount(self):
        for field, amount in zip(PRICE_FIELDS, (80000, 80, 160000, 160)):
            serializer = RoomPriceDiscountSerializer(data={"timing_mode": "manual", field.replace("_mmk_", "_base_"): amount}, context={"room_type": self.room_type})
            self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_unconfigured_rooms_are_hidden_and_rejected(self):
        self.room_type.room_price_setup = False
        self.room_type.save()
        ensure_daily_inventory_for_room_type(self.room_type, self.start, days=2)
        self.assertEqual(availability_for_hotel(self.hotel, self.start, self.end), [])
        for operation in (estimate_booking, create_booking):
            with self.assertRaises(ValidationError):
                operation(self.payload)
        self.assertFalse(Booking.objects.exists())

    def test_confirmation_email_uses_both_reception_phones(self):
        from booking.booking_services.email import build_booking_confirmation_context

        booking, _ = create_booking(self.payload)
        booking.hotel.phone = "+959111111111"
        booking.hotel.core_snapshot = {"merchant_verification": {
            "reception_phone_one": "+959222222222",
            "reception_phone_two": "+959333333333",
        }}
        context = build_booking_confirmation_context(booking, SimpleNamespace(name="Guest"))
        self.assertEqual(context["hotel_phones"], ["+959222222222", "+959333333333"])
        html = render_to_string("emails/booking_confirmation.html", context)
        self.assertIn("+959222222222", html)
        self.assertIn("+959333333333", html)
        self.assertNotIn("+959111111111", html)

    def test_confirmation_email_rounds_mmk_charges_for_display(self):
        from booking.booking_services.email import build_booking_confirmation_context

        booking, _ = create_booking(self.payload)
        booking.invoices.all().delete()
        booking.add_on_total = Decimal("0.20")
        booking.service_charge_total = Decimal("6.30")
        booking.tax_total = Decimal("10.50")
        booking.grand_total = Decimal("227")
        context = build_booking_confirmation_context(booking, SimpleNamespace(name="Guest"))
        self.assertEqual(context["additional_charges"], "MMK 0")
        self.assertEqual(context["service_charges"], "MMK 6")
        self.assertEqual(context["taxes"], "MMK 11")
        self.assertEqual(context["total_price"], "MMK 227")

    def test_quote_booking_invoice_and_email_use_net_room_amount(self):
        from booking.booking_services.email import build_booking_confirmation_context
        discount = self.discount()
        ensure_daily_inventory_for_room_type(self.room_type, self.start, days=2)
        available = availability_for_hotel(self.hotel, self.start, self.end)
        self.assertEqual(available[0]["rate_plans"][0]["total"], Decimal("180000"))
        self.assertEqual(available[0]["default_price"]["base_price"], Decimal("80000"))
        self.assertEqual(estimate_booking(self.payload)["room_total"], Decimal("180000"))
        booking, _ = create_booking(self.payload)
        self.assertEqual(list(booking.rooms.get().nights.order_by("stay_date").values_list("unit_price", flat=True)), [Decimal("80000"), Decimal("100000")])
        invoice = booking.invoices.first()
        self.assertEqual(invoice.discount_total, 0)
        self.assertEqual(sum(line.total for line in invoice.lines.filter(metadata__line_type="room")), Decimal("180000"))
        from booking.booking_services.receipt import build_invoice_snapshot, build_receipt_snapshot
        from booking.services import record_payment
        snapshot = build_invoice_snapshot(invoice)
        self.assertEqual(Decimal(snapshot["invoice"]["room_charge_total"]), Decimal("180000"))
        payment = record_payment(booking, {"provider": "cash", "amount": Decimal("180000"), "status": "paid"})
        receipt = build_receipt_snapshot(payment)
        self.assertEqual(Decimal(receipt["invoice"]["room_charge_total"]), Decimal("180000"))
        context = build_booking_confirmation_context(booking, SimpleNamespace(name="Guest"))
        self.assertNotIn("Discount", render_to_string("emails/booking_confirmation.html", context))
        discount.ended_at = timezone.now()
        discount.save()
        self.assertEqual(estimate_booking(self.payload)["room_total"], Decimal("200000"))
        self.assertEqual(booking.rooms.get().nights.get(stay_date=self.start).unit_price, Decimal("80000"))

    def test_campaign_boundaries_markets_overrides_and_latest_currency(self):
        self.discount(local_usd_price="80")
        self.discount(local_mmk_price="70000")
        discounts = list(self.room_type.price_discounts.all())
        self.assertEqual(_rate_amounts(None, self.plan, self.start, "local", discounts), (Decimal("70000"), Decimal("80")))
        for day, market in ((self.start - timedelta(days=1), "local"), (self.start + timedelta(days=1), "local"), (self.start, "foreign")):
            self.assertEqual(_rate_amounts(None, self.plan, day, market, discounts)[0], Decimal("100000"))
        rule = DailyRate.objects.create(rate_plan=self.plan, stay_date=self.start, price=120000)
        self.assertEqual(_rate_amounts(rule, self.plan, self.start, "local", discounts)[0], Decimal("70000"))
        rule.base_price = Decimal("60000")
        self.assertEqual(_rate_amounts(rule, self.plan, self.start, "local", discounts)[0], Decimal("60000"))

    @override_settings(BOOKING_ADMIN_API_KEY="key")
    def test_api_setup_discount_end_and_business_scope(self):
        client = APIClient()
        client.credentials(HTTP_X_BOOKING_ADMIN_KEY="key", HTTP_X_BOOKING_BUSINESS_ID="77")
        url = f"/api/v1/admin/room-types/{self.room_type.id}"
        response = client.patch(url + "/room-price/", {"local_base_price": "120000"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.base_price, Decimal("120000"))
        response = client.post(url + "/discounts/", {"timing_mode": "manual", "local_base_price": "96000"}, format="json")
        self.assertEqual(response.data["status_code"], 201, response.data)
        discount_id = response.data["data"]["id"]
        for _ in range(2):
            response = client.post(url + f"/discounts/{discount_id}/end/", {}, format="json")
            self.assertEqual(response.data["data"]["status"], "ended")
        self.assertEqual(client.post("/api/v1/admin/room-types/", {}, format="json").status_code, 405)
        client.credentials(HTTP_X_BOOKING_ADMIN_KEY="key", HTTP_X_BOOKING_BUSINESS_ID="999")
        self.assertEqual(client.get(url + "/discounts/").status_code, 404)

    def test_setup_requires_at_least_one_amount(self):
        self.room_type.local_mmk_price = self.room_type.local_usd_price = None
        self.room_type.foreign_mmk_price = self.room_type.foreign_usd_price = None
        serializer = RoomPriceSetupSerializer(data={}, context={"room_type": self.room_type})
        self.assertFalse(serializer.is_valid())
        for field in PRICE_FIELDS:
            serializer = RoomPriceSetupSerializer(data={field.replace("_mmk_", "_base_"): "100"}, context={"room_type": self.room_type})
            self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_display_only_price_does_not_publish_a_free_base_currency_plan(self):
        from booking.room_pricing import sync_market_price
        self.room_type.local_mmk_price = None
        plan = sync_market_price(self.room_type, "local")
        self.assertFalse(plan.is_active)
        self.assertEqual(plan.usd_display_price, Decimal("100"))
        self.assertTrue(self.room_type.room_price_setup)

    @override_settings(BOOKING_INVENTORY_WINDOW_DAYS=2)
    def test_core_sync_creates_unpriced_room_and_preserves_configured_prices(self):
        class Client:
            def provisioning_bundle(client, business_id):
                return {"business": {"id": business_id, "name": "Hotel"}, "access": {"status": "active", "package": "ota_pms"},
                    "room_types": [{"id": 301, "name": "Updated", "rate_plans": [{"code": "core-local", "guest_market": "local", "base_price": 1}]},
                                   {"id": 999, "name": "Unpriced"}]}
        sync_business_from_core(77, client=Client())
        self.room_type.refresh_from_db()
        self.assertEqual(self.room_type.local_mmk_price, Decimal("100000"))
        self.assertEqual(self.room_type.rate_plans.get(code="core-local").base_price, Decimal("100000"))
        self.assertFalse(RoomType.objects.get(core_room_type_id=999).room_price_setup)

    def test_migration_backfills_legacy_prices(self):
        self.room_type.room_price_setup = False
        self.room_type.local_mmk_price = None
        self.room_type.save()
        migration = import_module("booking.migrations.0076_room_price_setup_and_discounts")
        migration.backfill_room_prices(apps, SimpleNamespace(connection=connection))
        self.room_type.refresh_from_db()
        self.assertTrue(self.room_type.room_price_setup)
        self.assertEqual(self.room_type.local_mmk_price, Decimal("100000"))

    def guest_availability(self, market="local", currency="MMK"):
        from booking.services import availability_for_hotel_with_display
        ensure_daily_inventory_for_room_type(self.room_type, self.start, days=2)
        return availability_for_hotel_with_display(
            self.hotel, self.start, self.end, guest_market=market, display_currency=currency,
        )[0]

    def test_guest_promo_fields_match_each_night_and_first_night_card(self):
        self.discount()
        room = self.guest_availability()
        expected = {"has_discount": True, "original_price": Decimal("100000"),
                    "discount_percentage": Decimal("20"), "discount_price": Decimal("80000")}
        for payload in (room["default_price"], room["rate_plans"][0], room["rate_plans"][0]["nightly_prices"][0]):
            for field, value in expected.items():
                self.assertEqual(payload[field], value)
        self.assertEqual(room["default_price"]["display_currency"], "MMK")
        for field in ("has_discount", "original_price", "discount_percentage", "discount_price", "price_currency", "price_date"):
            self.assertNotIn(field, room)
        second = room["rate_plans"][0]["nightly_prices"][1]
        self.assertFalse(second["has_discount"])
        self.assertIsNone(second["discount_price"])
        self.assertEqual(second["discount_percentage"], 0)
        self.assertEqual(second["original_price"], Decimal("100000"))
        self.assertEqual(room["rate_plans"][0]["total"], Decimal("180000"))

    def test_availability_usd_promo_is_independent_of_selected_currency(self):
        self.discount(local_usd_price='90')
        room = self.guest_availability(currency='MMK')
        plan = room['rate_plans'][0]
        for payload in (room['default_price'], plan, plan['nightly_prices'][0]):
            self.assertTrue(payload['usd_has_discount'])
            self.assertEqual(payload['usd_original_price'], 100)
            self.assertEqual(payload['usd_discount_price'], 90)
            self.assertEqual(payload['usd_discount_percentage'], 10)
        second = plan['nightly_prices'][1]
        self.assertFalse(second['usd_has_discount'])
        self.assertIsNone(second['usd_discount_price'])

    def test_availability_unconfigured_usd_has_no_discount(self):
        self.plan.usd_display_price = None
        self.plan.save()
        plan = self.guest_availability()['rate_plans'][0]
        self.assertFalse(plan['usd_has_discount'])
        self.assertIsNone(plan['usd_original_price'])
        self.assertEqual(plan['usd_discount_percentage'], 0)
        self.assertIsNone(plan['usd_discount_price'])

    def test_guest_without_campaign_has_no_promo_fields_or_badge(self):
        room = self.guest_availability()
        self.assertFalse(room["default_price"]["has_discount"])
        self.assertIsNone(room["default_price"]["discount_price"])
        self.assertEqual(room["default_price"]["original_price"], Decimal("100000"))
        self.assertEqual(room["default_price"]["discount_percentage"], 0)
        # A lower DailyRate alone is not a campaign discount.
        DailyRate.objects.create(rate_plan=self.plan, stay_date=self.start, price=60000)
        room = self.guest_availability()
        self.assertFalse(room["default_price"]["has_discount"])
        self.assertEqual(room["default_price"]["original_price"], Decimal("60000"))

    def test_guest_promo_keeps_base_and_usd_separate_when_displaying_usd(self):
        self.discount(local_usd_price="90", foreign_usd_price="160", foreign_mmk_price="150000")
        room = self.guest_availability(currency="USD")
        for payload in (room['default_price'], room['default_rate_plan'], room['rate_plans'][0], room['rate_plans'][0]['nightly_prices'][0]):
            self.assertEqual(payload['original_price'], Decimal('100000'))
            self.assertEqual(payload['discount_price'], Decimal('80000'))
            self.assertEqual(payload['discount_percentage'], Decimal('20'))
            self.assertEqual(payload['usd_original_price'], Decimal('100'))
            self.assertEqual(payload['usd_discount_price'], Decimal('90'))
            self.assertEqual(payload['usd_discount_percentage'], Decimal('10'))
        self.assertEqual(room['default_price']['display_price'], Decimal('90'))
        RatePlan.objects.create(room_type=self.room_type, code="foreign", name="Foreign", guest_market="foreign",
                               is_default=True, default_price=200000, usd_display_price=200)
        room = self.guest_availability(market="foreign", currency="USD")
        self.assertEqual(room["default_price"]["original_price"], Decimal("200000"))
        self.assertEqual(room["default_price"]["discount_price"], Decimal("150000"))
        self.assertEqual(room["default_price"]["discount_percentage"], Decimal("25"))
        self.assertEqual(room['default_price']['usd_discount_price'], Decimal('160'))
        self.assertEqual(room['default_price']['usd_discount_percentage'], Decimal('20'))

    def test_guest_promo_excludes_ended_future_and_cheaper_rates(self):
        discount = self.discount()
        DailyRate.objects.create(rate_plan=self.plan, stay_date=self.start, price=70000)
        room = self.guest_availability()
        self.assertFalse(room["default_price"]["has_discount"])
        self.assertEqual(room["default_price"]["original_price"], Decimal("70000"))
        discount.ended_at = timezone.now()
        discount.save()
        self.assertFalse(self.guest_availability()["default_price"]["has_discount"])
        self.discount(start_date=self.start + timedelta(days=1), end_date=self.end)
        room = self.guest_availability()
        self.assertFalse(room["default_price"]["has_discount"])
        self.assertTrue(room["rate_plans"][0]["nightly_prices"][1]["has_discount"])

    def test_guest_percentage_matches_actual_rate_before_campaign(self):
        self.discount()
        DailyRate.objects.create(rate_plan=self.plan, stay_date=self.start, price=120000)
        room = self.guest_availability()
        self.assertEqual(room["default_price"]["original_price"], Decimal("120000"))
        self.assertEqual(room["default_price"]["discount_price"], Decimal("80000"))
        self.assertEqual(room["default_price"]["discount_percentage"], Decimal("33.33"))

    def test_public_availability_serializes_guest_promo_fields(self):
        self.discount()
        ensure_daily_inventory_for_room_type(self.room_type, self.start, days=2)
        response = APIClient().get("/api/v1/public/hotels/77/availability/", {
            "check_in": str(self.start), "check_out": str(self.end), "adults": 1,
            "guest_market": "local", "display_currency": "MMK",
        })
        self.assertEqual(response.status_code, 200, response.data)
        room = response.json()["data"]["room_types"][0]
        self.assertTrue(room["default_price"]["has_discount"])
        self.assertEqual(room["default_price"]["original_price"], 100000)
        self.assertEqual(room["default_price"]["discount_percentage"], 20)
        self.assertEqual(room["default_price"]["discount_price"], 80000)
        self.assertIsNone(room["rate_plans"][0]["nightly_prices"][1]["discount_price"])

    def admin_client(self, business_id="77"):
        client = APIClient()
        client.credentials(HTTP_X_BOOKING_ADMIN_KEY="key", HTTP_X_BOOKING_BUSINESS_ID=business_id)
        return client

    @override_settings(BOOKING_ADMIN_API_KEY="key")
    def test_admin_room_list_detail_and_price_setup_include_discounts(self):
        discount = self.discount(timing_mode="manual", local_usd_price="20")
        client = self.admin_client()
        root = f"/api/v1/admin/room-types/{self.room_type.id}"
        for url in (root + "/", root + "/room-price/"):
            response = client.get(url)
            self.assertEqual(response.status_code, 200, response.data)
            row = response.data["data"]["discounts"][0]
            self.assertEqual(row["id"], discount.id)
            self.assertEqual(row["status"], "active")
            self.assertEqual(Decimal(str(row["local_base_price"])), Decimal("80000"))
            self.assertEqual(Decimal(str(row["local_base_percentage"])), Decimal("20"))
        response = client.get("/api/v1/admin/room-types/")
        rows = response.data["data"]
        if isinstance(rows, dict):
            rows = rows["results"]
        self.assertEqual(rows[0]["discounts"][0]["id"], discount.id)
        # No campaigns is an explicit empty array for rendering Add Discount.
        discount.delete()
        self.assertEqual(client.get(root + "/").data["data"]["discounts"], [])

    @override_settings(BOOKING_ADMIN_API_KEY="key")
    def test_admin_can_edit_discount_amounts_and_recalculate_percentage(self):
        discount = self.discount(timing_mode="manual", local_usd_price="20")
        discount.start_date = timezone.localdate() - timedelta(days=2)
        discount.save(update_fields=["start_date"])
        original_start = discount.start_date
        client = self.admin_client()
        url = f"/api/v1/admin/room-types/{self.room_type.id}/discounts/{discount.id}/"
        self.assertEqual(client.get(url).data["data"]["id"], discount.id)
        response = client.patch(url, {"local_base_price": "75000", "local_usd_price": None}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        discount.refresh_from_db()
        self.assertEqual(discount.local_mmk_price, Decimal("75000"))
        self.assertEqual(discount.local_mmk_percentage, Decimal("25"))
        self.assertIsNone(discount.local_usd_price)
        self.assertIsNone(discount.local_usd_percentage)
        self.assertEqual(discount.start_date, original_start)
        self.assertEqual(response.data["data"]["status"], "active")
        bad = client.patch(url, {"local_base_price": None}, format="json")
        self.assertEqual(bad.status_code, 400)
        discount.refresh_from_db()
        self.assertEqual(discount.local_mmk_price, Decimal("75000"))

    @override_settings(BOOKING_ADMIN_API_KEY="key")
    def test_edit_scheduled_dates_scope_and_ended_campaign(self):
        discount = self.discount()
        client = self.admin_client()
        root = f"/api/v1/admin/room-types/{self.room_type.id}"
        url = root + f"/discounts/{discount.id}/"
        response = client.patch(url, {"end_date": str(self.end), "local_base_price": "70000"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        discount.refresh_from_db()
        self.assertEqual(discount.end_date, self.end)
        self.assertEqual(discount.local_mmk_percentage, Decimal("30"))
        self.assertEqual(client.patch(url, {"end_date": str(self.start - timedelta(days=1))}, format="json").status_code, 400)
        self.assertEqual(self.admin_client("999").get(url).status_code, 404)
        other = RoomType.objects.create(hotel=self.hotel, core_room_type_id=302, name="Other")
        other_url = f"/api/v1/admin/room-types/{other.id}/discounts/{discount.id}/"
        self.assertEqual(client.get(other_url).status_code, 404)
        client.post(root + f"/discounts/{discount.id}/end/", {}, format="json")
        self.assertEqual(client.patch(url, {"local_base_price": "60000"}, format="json").status_code, 400)
        self.assertEqual(client.get(root + "/").data["data"]["discounts"], [])
        self.assertTrue(RoomPriceDiscount.objects.filter(pk=discount.pk, ended_at__isnull=False).exists())

    @override_settings(BOOKING_ADMIN_API_KEY="key")
    def test_admin_room_list_prefetches_discounts_in_one_query(self):
        from django.test.utils import CaptureQueriesContext
        self.discount()
        other = RoomType.objects.create(hotel=self.hotel, core_room_type_id=302, name="Other")
        RoomPriceDiscount.objects.create(room_type=other, timing_mode="manual", start_date=timezone.localdate(), local_mmk_price=10)
        with CaptureQueriesContext(connection) as queries:
            response = self.admin_client().get("/api/v1/admin/room-types/")
            self.assertEqual(response.status_code, 200)
        discount_queries = [query for query in queries if 'FROM "booking_roompricediscount"' in query["sql"]]
        self.assertEqual(len(discount_queries), 1)

    def test_public_catalog_returns_discounts_in_default_price_and_both_markets(self):
        self.room_type.core_snapshot={'local_base_price':1,'foreign_base_price':2,'local_usd_display_price':0}
        self.room_type.save(update_fields=['core_snapshot'])
        self.discount(timing_mode='manual',local_usd_price='90',foreign_mmk_price='150000',foreign_usd_price='160')
        RatePlan.objects.create(room_type=self.room_type,code='foreign',name='Foreign',guest_market='foreign',is_default=True,default_price=200000,usd_display_price=200)
        for url in ('/api/v1/public/room-types/', '/api/v1/public/hotels/77/room-types/', '/api/v1/public/hotels/77/ota-room-types/'):
            response=APIClient().get(url,{'business_id':77,'guest_market':'local','display_currency':'USD'})
            self.assertEqual(response.status_code,200,response.data)
            room=response.json()['data']['room_types'][0]
            self.assertTrue(room['default_price']['has_discount'])
            self.assertEqual(room['default_price']['original_price'],100000)
            self.assertEqual(room['default_price']['discount_price'],80000)
            self.assertEqual(room['default_price']['discount_percentage'],20)
            for payload in (room['default_price'], room['rate_plans'][0]):
                self.assertEqual(payload['original_price'], 100000)
                self.assertEqual(payload['discount_price'], 80000)
                self.assertEqual(payload['discount_percentage'], 20)
                self.assertTrue(payload['usd_has_discount'])
                self.assertEqual(payload['usd_original_price'], 100)
                self.assertEqual(payload['usd_discount_price'], 90)
                self.assertEqual(payload['usd_discount_percentage'], 10)
            local=room['default_prices']['local']; foreign=room['default_prices']['foreign']
            self.assertEqual(local['base_price'],80000)
            self.assertEqual(local['original_price'],100000)
            self.assertEqual(local['discount_price'],80000)
            self.assertEqual(local['discount_percentage'],20)
            self.assertEqual(local['usd_display_price'],90)
            self.assertEqual(local['usd_original_price'],100)
            self.assertEqual(local['usd_discount_price'],90)
            self.assertEqual(local['usd_discount_percentage'],10)
            self.assertEqual(foreign['base_price'],150000)
            self.assertEqual(foreign['usd_display_price'],160)
            self.assertEqual(foreign['discount_price'],150000)
            self.assertEqual(foreign['discount_percentage'],25)
            self.assertEqual(foreign['usd_discount_price'],160)
            self.assertEqual(foreign['usd_discount_percentage'],20)

    def test_availability_default_prices_use_stay_date_for_both_markets(self):
        self.discount(foreign_mmk_price='150000')
        room=self.guest_availability()
        self.assertEqual(room['default_prices']['local']['base_price'],Decimal('80000'))
        self.assertEqual(room['default_prices']['foreign']['base_price'],Decimal('150000'))
        self.assertEqual(room['default_prices']['local']['discount_price'],Decimal('80000'))
        self.assertEqual(room['default_prices']['foreign']['discount_price'],Decimal('150000'))
        self.assertEqual(room['default_prices']['local']['price_date'],str(self.start))
        # A future campaign must not appear in today's catalogue.
        response=APIClient().get('/api/v1/public/room-types/',{'business_id':77,'guest_market':'local'})
        today=response.json()['data']['room_types'][0]
        self.assertFalse(today['default_price']['has_discount'])
        self.assertFalse(today['default_prices']['local']['has_discount'])
        self.assertIsNone(today['default_prices']['foreign']['discount_price'])

    def test_catalog_no_discount_ended_and_null_prices(self):
        self.room_type.local_usd_price=None
        self.room_type.foreign_mmk_price=None
        self.room_type.foreign_usd_price=None
        self.room_type.save()
        discount=self.discount(timing_mode='manual')
        discount.ended_at=timezone.now()
        discount.save()
        room=APIClient().get('/api/v1/public/room-types/',{'business_id':77}).json()['data']['room_types'][0]
        self.assertFalse(room['default_price']['has_discount'])
        self.assertIsNone(room['default_price']['discount_price'])
        self.assertIsNone(room['default_prices']['local']['usd_discount_price'])
        self.assertFalse(room['default_prices']['local']['usd_has_discount'])
        self.assertIsNone(room['default_prices']['foreign']['original_price'])
        self.assertFalse(room['default_prices']['foreign']['has_discount'])

    def test_public_catalog_prefetches_discounts_once(self):
        from django.test.utils import CaptureQueriesContext
        self.discount(timing_mode='manual')
        RoomType.objects.create(hotel=self.hotel,core_room_type_id=999,name='Other')
        with CaptureQueriesContext(connection) as queries:
            response=APIClient().get('/api/v1/public/room-types/',{'business_id':77})
            self.assertEqual(response.status_code,200)
        self.assertEqual(sum('FROM "booking_roompricediscount"' in query['sql'] for query in queries),1)

    def test_catalog_campaign_date_uses_hotel_timezone(self):
        from datetime import date, datetime, timezone as dt_timezone
        from unittest.mock import patch
        self.hotel.timezone='Asia/Yangon'
        self.hotel.save(update_fields=['timezone'])
        self.discount(start_date=date(2026,11,3),end_date=date(2026,11,3))
        with patch('django.utils.timezone.now',return_value=datetime(2026,11,2,20,tzinfo=dt_timezone.utc)):
            row=APIClient().get('/api/v1/public/room-types/',{'business_id':77}).json()['data']['room_types'][0]
            self.assertEqual(row['default_prices']['local']['price_date'],'2026-11-03')
            self.assertTrue(row['default_price']['has_discount'])
            self.hotel.timezone='America/New_York'
            self.hotel.save(update_fields=['timezone'])
            row=APIClient().get('/api/v1/public/room-types/',{'business_id':77}).json()['data']['room_types'][0]
            self.assertEqual(row['default_prices']['local']['price_date'],'2026-11-02')
            self.assertFalse(row['default_price']['has_discount'])


    @override_settings(BOOKING_ADMIN_API_KEY="key")
    def test_admin_discount_arrays_only_include_active_and_scheduled(self):
        active=self.discount(timing_mode="manual")
        scheduled=self.discount()
        ended=self.discount(timing_mode="manual")
        ended.ended_at=timezone.now()
        ended.save()
        expired=self.discount(start_date=timezone.localdate()-timedelta(days=2),end_date=timezone.localdate()-timedelta(days=1))
        client=self.admin_client()
        root=f"/api/v1/admin/room-types/{self.room_type.id}"
        for url in (root+'/',root+'/room-price/',root+'/discounts/'):
            response=client.get(url)
            self.assertEqual(response.status_code,200,response.data)
            discounts=response.data['data']['discounts']
            self.assertEqual({item['id'] for item in discounts},{active.pk,scheduled.pk})
            self.assertEqual({item['status'] for item in discounts},{'active','scheduled'})
        response=client.get('/api/v1/admin/room-types/')
        rows=response.data['data']
        if isinstance(rows,dict):rows=rows['results']
        self.assertEqual({item['id'] for item in rows[0]['discounts']},{active.pk,scheduled.pk})
        self.assertEqual(self.room_type.price_discounts.count(),4)

    @override_settings(BOOKING_ADMIN_API_KEY='key')
    def test_base_price_contract_on_setup_and_all_discount_actions(self):
        client = self.admin_client()
        root = f'/api/v1/admin/room-types/{self.room_type.id}'
        prices = {'local_base_price': 120000, 'local_usd_price': 110,
                  'foreign_base_price': 220000, 'foreign_usd_price': 210}
        response = client.put(root + '/room-price/', prices, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['base_currency'], 'MMK')
        for field, value in prices.items():
            self.assertEqual(response.data['data'][field], value)
        self.assertFalse(any('_mmk_price' in field for field in response.data['data']))
        response = client.patch(root + '/room-price/', {'foreign_mmk_price': '220000'}, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['foreign_base_price'], 220000)
        self.assertNotIn('foreign_mmk_price', response.data['data'])
        discounted = {'local_base_price': 96000, 'local_usd_price': 88,
                      'foreign_base_price': 176000, 'foreign_usd_price': 168}
        response = client.post(root + '/discounts/', {'timing_mode': 'manual', **discounted}, format='json')
        self.assertEqual(response.data['status_code'], 201, response.data)
        pk = response.data['data']['id']
        url = root + f'/discounts/{pk}/'
        for method, body in (('patch', {'local_base_price': 90000}),
                             ('put', {'timing_mode': 'manual', **discounted})):
            result = getattr(client, method)(url, body, format='json')
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(client.patch(url, {'local_base_price': 120000}, format='json').status_code, 400)
        for response in (client.get(url), client.get(root + '/discounts/'), client.post(url + 'end/')):
            row = response.data['data']
            if 'discounts' in row:
                row = row['discounts'][0]
            self.assertEqual(row['local_base_price'], 96000)
            self.assertEqual(Decimal(str(row['local_base_percentage'])), 20)
            self.assertEqual(row['foreign_base_price'], 176000)
            self.assertEqual(Decimal(str(row['foreign_base_percentage'])), 20)
            self.assertFalse(any('_mmk_' in field for field in row))
        self.assertEqual(client.patch(root + '/room-price/', {'local_mmk_price': 1}, format='json').status_code, 400)
        self.assertEqual(client.post(root + '/discounts/', {'timing_mode': 'manual', 'local_mmk_price': 1}, format='json').status_code, 400)
        self.room_type.refresh_from_db()
        self.assertEqual(self.room_type.local_mmk_price, 120000)
