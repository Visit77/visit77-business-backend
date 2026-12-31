from django.test import SimpleTestCase
from booking.money_display import format_money
from booking.hourly_booking_pricing import room_charge_description
from booking.booking_services.receipt import _charge_display_rows


class MoneyDisplayTests(SimpleTestCase):
    def test_grouped_amounts_preserve_currency_rounding(self):
        self.assertEqual(format_money(1500000, 'MMK'), 'MMK 1,500,000')
        self.assertEqual(format_money(2700, 'MMK'), 'MMK 2,700')
        self.assertEqual(format_money('2700.50', 'USD'), 'USD 2,700.50')

    def test_hourly_rate_and_total_have_grouping(self):
        metadata = {'rate_type': 'hourly', 'duration_hours': 3, 'display_title': 'Deluxe'}
        description = room_charge_description(dict(metadata, quantity=1, unit_price=1500000, currency='MMK'))
        self.assertEqual(description, '1 x Hourly (3) x MMK 1,500,000')
        rows = _charge_display_rows({'metadata': metadata, 'quantity': 1,
            'unit_price': 1500000, 'total': 1500000}, 'MMK')
        self.assertIn('MMK 1,500,000', rows[1][0])
        self.assertEqual(rows[1][1], 'MMK 1,500,000')

    def test_saved_display_description_rate_is_formatted(self):
        rows = _charge_display_rows({'metadata': {'display_title': 'Laundry',
            'display_description': '1 x MMK 2700'}, 'total': 2700}, 'MMK')
        self.assertEqual(rows[1], ('1 x MMK 2,700', 'MMK 2,700'))
