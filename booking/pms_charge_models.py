import uuid
from django.db import models


class PMSStayCharge(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    booking = models.ForeignKey('booking.Booking', on_delete=models.PROTECT, related_name='stay_charges')
    number = models.PositiveIntegerField()
    status = models.CharField(max_length=16, default='unbilled', choices=[('unbilled','Unbilled'),('invoiced','Invoiced'),('cancelled','Cancelled')])
    lines = models.JSONField(default=list)
    taxes = models.JSONField(default=list)
    discount_rule = models.JSONField(null=True, blank=True)
    adjustment_rule = models.JSONField(null=True, blank=True)
    discount_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    adjustment = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    note = models.TextField(blank=True)
    invoice = models.OneToOneField('booking.Invoice', on_delete=models.PROTECT, null=True, blank=True, related_name='stay_charge')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['number']
        constraints = [models.UniqueConstraint(fields=['booking','number'], name='uniq_booking_stay_charge_number')]


class PMSPaymentOperation(models.Model):
    booking = models.ForeignKey('booking.Booking', on_delete=models.PROTECT)
    key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['booking','key'],name='uniq_pms_payment_operation')]
