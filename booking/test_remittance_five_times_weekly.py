from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from django.test import TestCase
from django.core.management import call_command
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate
from booking.models import Hotel, Booking, Invoice, Payment, OTARevenueLedger, OTARemittance, OTARemittanceItem
from booking.remittance_services import active_payout_period, generate_previous_week_remittances, generate_weekly_remittance, refresh_current_week_remittance


class FiveTimesWeeklyRemittanceTests(TestCase):
    def setUp(self):
        self.hotel=Hotel.objects.create(core_business_id=77,name='Hotel',package='ota',timezone='Asia/Yangon')

    def test_default_periods_cover_each_day_once_and_friday_through_sunday_stay_together(self):
        self.assertEqual(self.hotel.remittance_payout_option,'five_times_weekly')
        monday=date(2026,11,2)
        for day in range(7):
            expected=(monday+timedelta(days=day),)*2 if day<4 else (monday+timedelta(days=4),monday+timedelta(days=6))
            self.assertEqual(active_payout_period(self.hotel,monday+timedelta(days=day)),expected)

    @patch('booking.remittance_services.sync_all_payment_ledgers')
    @patch('booking.remittance_services.generate_weekly_remittance')
    def test_monday_to_friday_payouts_and_month_year_boundaries(self,generate,sync):
        for day,start,end in [
            (date(2026,11,2),date(2026,10,30),date(2026,11,1)),
            (date(2026,11,3),date(2026,11,2),date(2026,11,2)),
            (date(2026,11,4),date(2026,11,3),date(2026,11,3)),
            (date(2026,11,5),date(2026,11,4),date(2026,11,4)),
            (date(2026,11,6),date(2026,11,5),date(2026,11,5)),
            (date(2027,1,4),date(2027,1,1),date(2027,1,3)),
            (date(2027,1,1),date(2026,12,31),date(2026,12,31))]:
            generate.reset_mock()
            generate_previous_week_remittances(day)
            generate.assert_called_once_with(self.hotel,start,end)

    @patch('booking.remittance_services.sync_all_payment_ledgers')
    @patch('booking.remittance_services.generate_weekly_remittance')
    def test_weekend_does_not_generate_a_payout(self,generate,sync):
        for day in [date(2026,11,7),date(2026,11,8)]:
            self.assertEqual(generate_previous_week_remittances(day),[])
        generate.assert_not_called()

    @patch('booking.remittance_services.generate_weekly_remittance')
    def test_refresh_finalizes_closed_days_and_keeps_weekend_accruing(self,generate):
        refresh_current_week_remittance(self.hotel,date(2026,11,7),sync_ledger=False)
        self.assertEqual(len(generate.call_args_list),5)
        self.assertEqual(generate.call_args_list[-1].args[1:],(date(2026,11,6),date(2026,11,8)))
        self.assertEqual(generate.call_args_list[-1].kwargs,{'accruing':True})
        for call,day in zip(generate.call_args_list[:4],range(2,6)):
            self.assertEqual(call.args[1:],(date(2026,11,day),date(2026,11,day)))

    def test_ledger_entries_not_duplicated_between_daily_and_weekend_statements(self):
        booking=Booking.objects.create(hotel=self.hotel,source='ota',reference='FIVE',status='confirmed',
            check_in=date(2026,11,1),check_out=date(2026,11,10))
        invoice=Invoice.objects.create(booking=booking,charge_scope='ota',currency='MMK')
        payment=Payment.objects.create(booking=booking,invoice=invoice,provider='cash',amount=700,currency='MMK')
        for day in range(7):
            OTARevenueLedger.objects.create(hotel=self.hotel,booking=booking,payment=payment,
                event_key=f'five:{day}',event_type='booking_collection',gross_amount=100,
                effective_at=datetime.combine(date(2026,11,2)+timedelta(days=day),time.min,tzinfo=ZoneInfo('Asia/Yangon')))
        periods=[(date(2026,11,d),date(2026,11,d),1) for d in range(2,6)]+[(date(2026,11,6),date(2026,11,8),3)]
        for start,end,count in periods:
            row=generate_weekly_remittance(self.hotel,start,end)
            self.assertEqual(row.items.count(),count)
            self.assertEqual(generate_weekly_remittance(self.hotel,start,end).pk,row.pk)
        self.assertEqual(OTARemittanceItem.objects.count(),7)

    def test_cutover_command_is_previewed_then_next_monday_without_rewriting_paid_statement(self):
        self.hotel.remittance_payout_option='three_times_weekly';self.hotel.save()
        statement=OTARemittance.objects.create(hotel=self.hotel,period_from=date(2026,11,2),period_to=date(2026,11,3),status='paid')
        before=(statement.period_from,statement.period_to,statement.status)
        fixed_now=datetime(2026,11,5,6,tzinfo=ZoneInfo('UTC'))
        with patch('booking.management.commands.set_three_times_weekly_remittances.timezone.now',return_value=fixed_now):
            call_command('set_five_times_weekly_remittances',stdout=StringIO())
            self.hotel.refresh_from_db();self.assertEqual(self.hotel.remittance_payout_option,'three_times_weekly')
            call_command('set_five_times_weekly_remittances',apply=True,stdout=StringIO())
            call_command('set_five_times_weekly_remittances',apply=True,stdout=StringIO())
        self.hotel.refresh_from_db();statement.refresh_from_db()
        self.assertEqual((statement.period_from,statement.period_to,statement.status),before)
        self.assertEqual(self.hotel.remittance_payout_effective_date,date(2026,11,9))
        self.assertEqual(self.hotel.remittance_payout_option_for(date(2026,11,8)),'three_times_weekly')
        self.assertEqual(self.hotel.remittance_payout_option_for(date(2026,11,9)),'five_times_weekly')

    def test_superadmin_choices_counts_and_filter_accept_five_times(self):
        from booking.remittance_views import SuperAdminHotelPayoutOptionView,SuperAdminRemittanceListView
        user=SimpleNamespace(is_authenticated=True,is_superuser=True)
        request=APIRequestFactory().get('/');force_authenticate(request,user=user)
        response=SuperAdminHotelPayoutOptionView.as_view()(request,hotel_id=self.hotel.pk)
        self.assertIn('five_times_weekly',[x['value'] for x in response.data['data']['choices']])
        OTARemittance.objects.create(hotel=self.hotel,period_from=date(2026,11,2),period_to=date(2026,11,2),status='pending',gross_booking_amount=100,net_remittance_amount=95)
        request=APIRequestFactory().get('/',{'payout_option':'five_times_weekly'});force_authenticate(request,user=user)
        response=SuperAdminRemittanceListView.as_view()(request)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['payout_counts']['five_times_weekly'],1)

    def test_friday_weekend_statement_is_on_monday_payment_page(self):
        from booking.test_remittance_payment_dates import RemittancePaymentDateTests
        weekend=OTARemittance.objects.create(hotel=self.hotel,period_from=date(2026,11,6),period_to=date(2026,11,8),
            status='pending',gross_booking_amount=300,net_remittance_amount=285)
        OTARemittance.objects.create(hotel=self.hotel,period_from=date(2026,11,9),period_to=date(2026,11,9),
            status='pending',gross_booking_amount=100,net_remittance_amount=95)
        helper=RemittancePaymentDateTests()
        monday=helper.get('2026-11-09/').data['data']
        self.assertEqual(monday['total_amounts'],{'MMK':285})
        self.assertEqual(monday['hotel_count'],1)
        self.assertEqual(helper.get('2026-11-07/').data['data']['hotel_count'],0)
        self.assertEqual(helper.get('2026-11-10/').data['data']['total_amounts'],{'MMK':95})

    def test_new_cutover_preserves_actual_current_option_when_an_older_switch_is_pending(self):
        self.hotel.remittance_payout_option='three_times_weekly'
        self.hotel.previous_remittance_payout_option='weekly'
        self.hotel.remittance_payout_effective_date=date(2026,11,9)
        self.hotel.save()
        with patch('booking.management.commands.set_three_times_weekly_remittances.timezone.now',
                   return_value=datetime(2026,11,5,6,tzinfo=ZoneInfo('UTC'))):
            call_command('set_five_times_weekly_remittances',apply=True,stdout=StringIO())
        self.hotel.refresh_from_db()
        self.assertEqual(self.hotel.remittance_payout_option_for(date(2026,11,8)),'weekly')
        self.assertEqual(self.hotel.remittance_payout_option_for(date(2026,11,9)),'five_times_weekly')
