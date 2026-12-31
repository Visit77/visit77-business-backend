from decimal import Decimal
from django.test import TestCase, override_settings
from booking.models import Invoice, Payment
from booking.services import create_invoice, record_payment
from booking.serializers import InvoiceSerializer


@override_settings(BOOKING_ADMIN_API_KEY='test-charge-key',BOOKING_REQUIRE_BUSINESS_SCOPE=True)
class PMSPendingTotalsTests(TestCase):
    def setUp(self):
        from booking.test_pms_stay_charges import PMSStayChargeTests
        f=PMSStayChargeTests();f.setUp()
        self.booking=f.booking
        self.invoice=create_invoice(self.booking,Invoice.Type.EXTRA_SERVICE,
            [{'description':'Room','quantity':1,'unit_price':150000,'metadata':{'line_type':'room'}}],
            charge_scope=Invoice.ChargeScope.PMS)
        self.pay(50000)

    def pay(self,amount):
        return record_payment(self.booking,{'invoice_id':self.invoice.pk,'amount':Decimal(amount),
            'provider':'cash','status':'paid'},auto_assign=False)

    def add_services(self):
        from booking.services import _replace_invoice_lines
        _replace_invoice_lines(self.invoice,[
            {'description':'Room','quantity':1,'unit_price':150000,'metadata':{'line_type':'room'}},
            {'description':'Airport Taxi','quantity':1,'unit_price':70000,'metadata':{'line_type':'manual_charge'}},
            {'description':'Beer','quantity':1,'unit_price':5000,'metadata':{'line_type':'manual_charge'}}],tax_total=Decimal(1000))
        self.invoice.refresh_from_db()

    def test_carry_forward_balance_plus_additional_total_and_receipt_snapshot(self):
        self.add_services()
        groups=InvoiceSerializer(self.invoice).data['pending_charge_groups']
        self.assertEqual(groups['total_additional_charges'],76000)
        self.assertEqual(groups['previous_balance'],100000)
        self.assertEqual(groups['grand_total'],176000)
        summary=InvoiceSerializer(self.invoice).data['payment_summary']
        self.assertEqual(summary['pending_charges_total'],76000)
        self.assertEqual(summary['amount_due'],176000)
        payment=self.pay(176000)
        frozen=payment.receipt_snapshot['pending_charge_groups']
        self.assertEqual(Decimal(frozen['total_additional_charges']),76000)
        self.assertEqual(Decimal(frozen['grand_total']),176000)
        self.assertEqual(Decimal(payment.receipt_snapshot['remaining_balance']),0)
        self.invoice.refresh_from_db()
        groups=InvoiceSerializer(self.invoice).data['pending_charge_groups']
        self.assertEqual(groups['total_additional_charges'],0)
        self.assertEqual(groups['grand_total'],0)

    def test_partial_payment_without_new_services_carries_only_remaining(self):
        self.invoice.refresh_from_db()
        groups=InvoiceSerializer(self.invoice).data['pending_charge_groups']
        self.assertEqual(groups['total_additional_charges'],0)
        self.assertEqual(groups['grand_total'],100000)
        self.add_services()
        payment=self.pay(26000)
        self.assertEqual(Decimal(payment.receipt_snapshot['pending_charge_groups']['grand_total']),176000)
        self.invoice.refresh_from_db()
        groups=InvoiceSerializer(self.invoice).data['pending_charge_groups']
        self.assertEqual(groups['previous_balance'],150000)
        self.assertEqual(groups['total_additional_charges'],0)
        self.assertEqual(groups['grand_total'],150000)

    def test_ota_scope_retains_existing_pending_grand_total_semantics(self):
        self.add_services()
        self.invoice.charge_scope=Invoice.ChargeScope.OTA
        self.invoice.save(update_fields=['charge_scope'])
        groups=InvoiceSerializer(self.invoice).data['pending_charge_groups']
        self.assertNotIn('total_additional_charges',groups)
        self.assertEqual(groups['grand_total'],76000)

    def test_historical_receipt_display_adapts_without_rewriting_snapshot(self):
        self.add_services()
        previous=self.invoice.receipts.order_by('created_at').last()
        payment=self.pay(26000)
        frozen=dict(payment.receipt_snapshot)
        groups=dict(frozen['pending_charge_groups'])
        groups['grand_total']=groups.pop('total_additional_charges')
        groups.pop('previous_balance')
        frozen['pending_charge_groups']=groups
        payment.receipt_snapshot=frozen
        payment.save(update_fields=['receipt_snapshot'])
        result=InvoiceSerializer().receipt_pending_charge_groups(payment, previous)
        self.assertEqual(result['total_additional_charges'],76000)
        self.assertEqual(result['grand_total'],176000)
        payment.refresh_from_db()
        self.assertEqual(payment.receipt_snapshot,frozen)
