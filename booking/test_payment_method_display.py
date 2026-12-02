from types import SimpleNamespace
from django.test import SimpleTestCase
from booking.serializers import PaymentSerializer


class PaymentMethodDisplayTests(SimpleTestCase):
    def test_gateway_is_not_used_as_guest_payment_method(self):
        self.assertIsNone(PaymentSerializer.get_payment_method(SimpleNamespace(provider='aya', metadata={})))

    def test_verified_card_type_takes_priority_and_channel_is_fallback(self):
        for metadata, expected in (
            ({'aya': {'card_type_name': 'Visa', 'channel': 'MPU'}}, 'Visa'),
            ({'aya': {'card_type_name': 'MMQR'}}, 'MMQR'),
            ({'aya': {'channel': 'mpu', 'method': 'WEB'}}, 'MPU'),
            ({'aya': {'channel': 'aya_pay'}}, 'AYA Pay'),
            ({'core_payment': {'payment_method': 'mastercard'}}, 'Mastercard'),
            ({'aya': {'method': 'QR'}}, None),
        ):
            with self.subTest(metadata=metadata):
                self.assertEqual(PaymentSerializer.get_payment_method(SimpleNamespace(metadata=metadata)), expected)
