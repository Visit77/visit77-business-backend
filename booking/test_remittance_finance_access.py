from datetime import date
from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.backends import TokenBackend

from booking.models import Booking, Hotel, OTARemittanceActor


@override_settings(CORE_JWT_SIGNING_KEY="finance-test-key", CORE_JWT_ALGORITHM="HS256")
class RemittanceFinanceAccessTests(TestCase):
    def setUp(self):
        from time import time
        token = TokenBackend("HS256", signing_key="finance-test-key").encode({
            "user_id": 42, "token_type": "access", "is_staff": True,
            "is_superuser": False, "exp": int(time()) + 300,
        })
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    @patch("booking.integrations.core.CoreClient.get", return_value={"finance_access": True})
    def test_finance_can_read_remittance_but_cannot_create_passcodes_or_change_schedule(self, core):
        for route in (
            "remittances/", "remittances/history/", "remittances/payment-list/",
            "remittances/payment-list/2026-11-06/",
            "remittances/payment-list/2026-11-06/export/", "remittance-actors/",
        ):
            response = self.client.get(f"/api/v1/superadmin/{route}")
            self.assertEqual(response.status_code, 200, route)
            response.close()
        core.assert_called_with("accounts/finance-access/")
        for method, action in (
            ("post", "check"), ("patch", "adjustment"), ("delete", "adjustment"),
            ("patch", "receipt"), ("post", "pay"),
        ):
            response = getattr(self.client, method)(f"/api/v1/superadmin/remittances/999/{action}/")
            self.assertEqual(response.status_code, 400, action)  # Missing remittance, after authorization.
        self.assertEqual(self.client.post("/api/v1/superadmin/remittance-actors/", {
            "name": "Self-assigned payer", "passcode": "123456", "access_rights": ["payer"],
        }, format="json").status_code, 403)
        self.assertFalse(OTARemittanceActor.objects.exists())
        self.assertEqual(self.client.post(
            "/api/v1/superadmin/hotels/1/remittance-payout-option/",
            {"payout_option": "weekly"}, format="json",
        ).status_code, 403)

        core.return_value = {"finance_access": False}
        self.assertEqual(self.client.get("/api/v1/superadmin/remittances/payment-list/").status_code, 403)

    @patch("booking.integrations.core.CoreClient.get", return_value={"finance_access": True})
    def test_finance_ota_booking_access_is_read_only(self, core):
        hotel = Hotel.objects.create(core_business_id=77, name="Test Hotel", package="ota")
        booking = Booking.objects.create(
            hotel=hotel, reference="FINANCE-OTA", status="confirmed",
            check_in=date(2026, 11, 6), check_out=date(2026, 11, 7), contact_name="Test Guest",
        )
        base = "/api/v1/superadmin/"
        follow_up = f"ota-bookings/{booking.pk}/follow-up/"
        for route in (
            "ota-bookings/?offset=1&limit=20", f"ota-bookings/{booking.pk}/",
            follow_up, "ota-booking-dashboard/",
        ):
            self.assertEqual(self.client.get(base + route).status_code, 200, route)
        self.assertEqual(self.client.patch(base + follow_up, {"note": "Changed"}, format="json").status_code, 403)
        core.return_value = {"finance_access": False}
        self.assertEqual(self.client.get(base + follow_up).status_code, 403)

    @patch("booking.integrations.core.CoreClient.get", return_value={"finance_access": True})
    def test_finance_can_read_detail_export_pdf_and_revocation_is_enforced(self, core):
        from booking.models import OTARemittance
        hotel = Hotel.objects.create(core_business_id=78, name="Finance Hotel", package="ota")
        record = OTARemittance.objects.create(hotel=hotel, period_from=date(2026, 11, 1),
            period_to=date(2026, 11, 7))
        base = f"/api/v1/superadmin/remittances/{record.id}/"
        for suffix in ("", "export/", "pdf/"):
            response = self.client.get(base + suffix)
            self.assertEqual(response.status_code, 200, suffix)
            response.close()
        core.return_value = {"finance_access": False}
        for suffix in ("", "export/", "pdf/"):
            self.assertEqual(self.client.get(base + suffix).status_code, 403, suffix)

    @patch("booking.integrations.core.CoreClient.get", return_value={"finance_access": True})
    def test_list_only_payable_hotels_or_paid_within_24_hours(self, core):
        from datetime import timedelta
        from django.utils import timezone
        from booking.models import OTARemittance
        now = timezone.now()
        visible = set()
        for index, (status, amount, hours) in enumerate((
            ('pending', 100, None), ('checked', 200, None), ('pending', 0, None),
            ('checked', -100, None), ('accruing', 500, None), ('paid', 100, 23),
            ('received', 200, 23), ('paid', 100, 25),
        )):
            hotel = Hotel.objects.create(core_business_id=200+index, name=f'Hotel {index}', package='ota_pms')
            OTARemittance.objects.create(hotel=hotel, period_from=date(2026,11,1), period_to=date(2026,11,7),
                status=status, net_remittance_amount=amount,
                paid_at=now-timedelta(hours=hours) if hours is not None else None)
            if index in (0, 1, 5, 6):
                visible.add(hotel.id)
        Hotel.objects.create(core_business_id=999, name='No statement', package='ota')
        response = self.client.get('/api/v1/superadmin/remittances/?limit=100')
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual({row['hotel_id'] for row in data['results']}, visible)
        self.assertEqual(data['count'], 4)
        self.assertEqual(data['payout_counts']['all'], 4)
        self.assertEqual(data['action_counts']['all'], 4)
        self.assertEqual(data['action_counts']['paid'], 2)
        self.assertEqual(data['paid_display_hours'], 24)

    @patch("booking.integrations.core.CoreClient.get", return_value={"finance_access": True})
    def test_hotel_unpaid_periods_include_recent_paid_and_link_existing_detail(self, core):
        from datetime import timedelta
        from django.utils import timezone
        from booking.models import OTARemittance
        hotel = Hotel.objects.create(core_business_id=777, name='Periods Hotel', package='ota')
        other = Hotel.objects.create(core_business_id=778, name='Other', package='ota')
        now = timezone.now()
        expected = []
        for index, (status, amount, hours) in enumerate((
            ('pending', 100, None), ('checked', 200, None), ('pending', 0, None),
            ('checked', -1, None), ('accruing', 300, None), ('failed', 400, None),
            ('paid', 100, 23), ('received', 200, 23), ('paid', 100, 25),
            ('received', 100, None),
        )):
            day = date(2026, 10, 1) + timedelta(days=index)
            row = OTARemittance.objects.create(hotel=hotel, period_from=day, period_to=day,
                status=status, net_remittance_amount=amount,
                paid_at=now-timedelta(hours=hours) if hours is not None else None)
            if index in (0, 1, 6, 7):
                expected.append(row.id)
        OTARemittance.objects.create(hotel=other, period_from=date(2026,10,1),
            period_to=date(2026,10,1), net_remittance_amount=100, status='pending')
        url = f'/api/v1/superadmin/hotels/{hotel.id}/remittances/unpaid/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual(data['unpaid_week_count'], 2)
        self.assertEqual(data['count'], 4)
        self.assertEqual([row['id'] for row in data['results']], expected[::-1])
        self.assertEqual([row['action'] for row in data['results']], ['paid', 'paid', 'pay', 'pay'])
        self.assertIn(f'/remittances/{expected[0]}/', data['results'][-1]['detail_url'])
        self.assertEqual(self.client.get(data['results'][-1]['detail_url']).status_code, 200)
        page = self.client.get(url, {'offset': 2, 'limit': 2}).data['data']
        self.assertEqual(page['unpaid_week_count'], 2)
        self.assertEqual(len(page['results']), 2)
        self.assertFalse(page['has_next'])
        self.assertEqual(self.client.get(url, {'offset': 0}).status_code, 400)
        core.return_value = {'finance_access': False}
        self.assertEqual(self.client.get(url).status_code, 403)
