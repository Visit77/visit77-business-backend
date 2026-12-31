from datetime import date, datetime, time
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo
from django.core.management import call_command, CommandError
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate
from booking.models import Hotel, Booking, Invoice, Payment, OTARevenueLedger, OTARemittance, OTARemittanceItem
from booking.remittance_services import generate_weekly_remittance, active_payout_period


class ImmediateFiveTimesWeeklyTests(TestCase):
    now=datetime(2026,12,31,6,tzinfo=ZoneInfo('UTC'))

    def setUp(self):
        self.hotel=Hotel.objects.create(core_business_id=9604,name='Royal Demo',package='ota',
            timezone='Asia/Yangon',remittance_payout_option='five_times_weekly',
            previous_remittance_payout_option='three_times_weekly',
            remittance_payout_effective_date=date(2027,1,4))

    def ledger(self,hotel,day,amount):
        booking=Booking.objects.create(hotel=hotel,source='ota',reference=f'{hotel.pk}-{day}',
            status='confirmed',check_in=date(2026,12,31),check_out=date(2027,1,2))
        invoice=Invoice.objects.create(booking=booking,charge_scope='ota',currency='MMK')
        payment=Payment.objects.create(booking=booking,invoice=invoice,provider='cash',amount=amount,currency='MMK')
        return OTARevenueLedger.objects.create(hotel=hotel,booking=booking,payment=payment,
            event_key=f'immediate:{hotel.pk}:{day}',event_type='booking_collection',gross_amount=amount,
            effective_at=datetime.combine(day,time(15),tzinfo=ZoneInfo('Asia/Yangon')))

    def run_command(self,**kwargs):
        out=StringIO()
        with patch('django.utils.timezone.now',return_value=self.now):
            call_command('set_five_times_weekly_remittances',immediate=True,stdout=out,**kwargs)
        return out.getvalue()

    def test_previously_scheduled_target_switches_now_and_dec30_is_payable(self):
        a=self.ledger(self.hotel,date(2026,12,30),95000)
        b=self.ledger(self.hotel,date(2026,12,31),10000)
        old=generate_weekly_remittance(self.hotel,date(2026,12,30),date(2026,12,31),accruing=True)
        old_id=old.pk
        before=sum(OTARemittanceItem.objects.values_list('gross_amount',flat=True))
        self.run_command(apply=True)
        self.hotel.refresh_from_db()
        self.assertEqual(self.hotel.remittance_payout_effective_date,date(2026,12,28))
        self.assertEqual(active_payout_period(self.hotel,date(2026,12,31)),(date(2026,12,31),)*2)
        self.assertFalse(OTARemittance.objects.filter(pk=old_id).exists())
        completed=OTARemittance.objects.get(hotel=self.hotel,period_from=date(2026,12,30),period_to=date(2026,12,30))
        self.assertEqual(completed.status,'pending')
        self.assertEqual(completed.net_remittance_amount,90250)
        current=OTARemittance.objects.get(hotel=self.hotel,period_from=date(2026,12,31),period_to=date(2026,12,31))
        self.assertEqual(current.status,'accruing')
        self.assertEqual(current.net_remittance_amount,9500)
        self.assertEqual(OTARemittanceItem.objects.count(),2)
        self.assertEqual(sum(OTARemittanceItem.objects.values_list('gross_amount',flat=True)),before)
        self.assertEqual(set(OTARemittanceItem.objects.values_list('ledger_entry_id',flat=True)),{a.pk,b.pk})
        self.assertTrue(completed.audit_logs.filter(action='payout_schedule_rebuilt').exists())
        from booking.remittance_views import SuperAdminRemittanceListView
        request=APIRequestFactory().get('/',{'business_id':9604})
        force_authenticate(request,user=SimpleNamespace(is_authenticated=True,is_superuser=True))
        with patch('django.utils.timezone.now',return_value=self.now):
            response=SuperAdminRemittanceListView.as_view()(request)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['results'][0]['core_business_id'],9604)
        ids=list(OTARemittance.objects.values_list('id',flat=True))
        self.run_command(apply=True)
        self.assertEqual(list(OTARemittance.objects.values_list('id',flat=True)),ids)
        self.assertEqual(OTARemittanceItem.objects.count(),2)

    def test_preview_is_read_only(self):
        self.ledger(self.hotel,date(2026,12,30),95000)
        row=generate_weekly_remittance(self.hotel,date(2026,12,30),date(2026,12,31),accruing=True)
        out=self.run_command()
        self.assertIn('WOULD UPDATE NOW',out)
        self.hotel.refresh_from_db();row.refresh_from_db()
        self.assertEqual(self.hotel.remittance_payout_effective_date,date(2027,1,4))
        self.assertEqual(row.status,'accruing')
        self.assertEqual(OTARemittance.objects.count(),1)

    def test_paid_checked_received_and_adjusted_statements_preserved(self):
        for index,status in enumerate(('paid','checked','received','pending')):
            hotel=Hotel.objects.create(core_business_id=9700+index,name=status,package='ota_pms',
                timezone='Asia/Yangon',remittance_payout_option='three_times_weekly')
            entry=self.ledger(hotel,date(2026,12,28),1000)
            protected=generate_weekly_remittance(hotel,date(2026,12,28),date(2026,12,29))
            protected.status=status
            if status=='pending':protected.adjustment_amount=100;protected.adjustment_note='Manual adjustment';protected.net_remittance_amount+=100
            protected.save()
            before=(protected.status,protected.period_from,protected.period_to,protected.net_remittance_amount,protected.adjustment_amount)
            self.run_command(apply=True,business_id=hotel.core_business_id)
            protected.refresh_from_db();hotel.refresh_from_db()
            self.assertEqual((protected.status,protected.period_from,protected.period_to,protected.net_remittance_amount,protected.adjustment_amount),before)
            self.assertEqual(OTARemittanceItem.objects.get(ledger_entry=entry).remittance_id,protected.pk)
            self.assertEqual(hotel.remittance_payout_option_for(date(2026,12,31)),'five_times_weekly')

    def test_all_hotels_switch_but_pms_only_stays_unchanged(self):
        other=Hotel.objects.create(core_business_id=111,name='Other',package='ota_pms',remittance_payout_option='weekly')
        pms=Hotel.objects.create(core_business_id=112,name='PMS',package='pms',remittance_payout_option='weekly')
        self.run_command(apply=True)
        other.refresh_from_db();self.hotel.refresh_from_db();pms.refresh_from_db()
        self.assertEqual(other.remittance_payout_option_for(date(2026,12,31)),'five_times_weekly')
        self.assertEqual(self.hotel.remittance_payout_option_for(date(2026,12,31)),'five_times_weekly')
        self.assertEqual(pms.remittance_payout_option,'weekly')

    def test_missing_ledger_links_aborts_all_hotel_changes(self):
        other=Hotel.objects.create(core_business_id=113,name='Broken',package='ota',remittance_payout_option='weekly')
        OTARemittance.objects.create(hotel=other,period_from=date(2026,12,28),period_to=date(2027,1,3),
            status='pending',net_remittance_amount=100)
        with self.assertRaisesMessage(CommandError,'rolled back for all selected hotels'):
            self.run_command(apply=True)
        self.hotel.refresh_from_db();other.refresh_from_db()
        self.assertEqual(self.hotel.remittance_payout_effective_date,date(2027,1,4))
        self.assertEqual(other.remittance_payout_option,'weekly')

    def test_prior_week_statements_are_not_rebuilt(self):
        old=OTARemittance.objects.create(hotel=self.hotel,period_from=date(2026,12,21),period_to=date(2026,12,22),
            status='pending',net_remittance_amount=100)
        self.run_command(apply=True)
        old.refresh_from_db();self.assertEqual(old.net_remittance_amount,100)
        self.assertEqual(old.period_to,date(2026,12,22))
