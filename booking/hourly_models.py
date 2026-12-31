"""Hourly configuration and timestamp reservations; physical rooms are shared with OTA/PMS."""
from django.db import models, transaction
from django.db.models import Q


class HourlyPackage(models.Model):
    hotel = models.ForeignKey('booking.Hotel', on_delete=models.PROTECT, related_name='hourly_packages')
    sequence_number = models.PositiveIntegerField(default=0, editable=False)
    name = models.CharField(max_length=120, editable=False)
    is_active = models.BooleanField(default=True)
    cleaning_minutes = models.PositiveSmallIntegerField(default=30)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['id']
        constraints = [models.UniqueConstraint(fields=['hotel', 'sequence_number'], name='hourly_unique_package_sequence')]

    def save(self, *args, **kwargs):
        from booking.models import Hotel
        from booking.hourly_packages import package_name
        with transaction.atomic():
            if self._state.adding:
                hotel = Hotel.objects.select_for_update().get(pk=self.hotel_id)
                self.sequence_number = hotel.hourly_package_sequence + 1
                hotel.hourly_package_sequence = self.sequence_number
                hotel.save(update_fields=['hourly_package_sequence'])
            self.name = package_name(self.sequence_number)
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {'name'}
            return super().save(*args, **kwargs)


class HourlyPackageRoomType(models.Model):
    package = models.ForeignKey(HourlyPackage, on_delete=models.CASCADE, related_name='room_type_links')
    room_type = models.OneToOneField('booking.RoomType', on_delete=models.PROTECT, related_name='hourly_package_link')


class HourlyRate(models.Model):
    class Kind(models.TextChoices):
        DAY = 'day', 'Day stay'
        NIGHT = 'night', 'Night stay'
        HOURLY = 'hourly', 'Hourly'

    package = models.ForeignKey(HourlyPackage, on_delete=models.CASCADE, related_name='rates')
    kind = models.CharField(max_length=10, choices=Kind.choices)
    currency = models.CharField(max_length=3, default='MMK')
    available_24_hours = models.BooleanField(default=False)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    price = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    breakfast_included = models.BooleanField(default=False)
    # Total price for each duration, not an hourly multiplier.
    prices = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ['id']
        constraints = [models.UniqueConstraint(fields=['package', 'kind'], condition=~Q(kind='hourly'), name='hourly_unique_fixed_rate')]


class HourlyRoom(models.Model):
    physical_room = models.OneToOneField('booking.PhysicalRoom', on_delete=models.PROTECT, related_name='hourly_config')
    is_active = models.BooleanField(default=True)


class HourlyClosure(models.Model):
    physical_room = models.ForeignKey('booking.PhysicalRoom', on_delete=models.PROTECT, related_name='hourly_closures')
    start_at = models.DateTimeField()
    end_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['-start_at', '-id']
        constraints = [models.CheckConstraint(condition=Q(end_at__isnull=True) | Q(end_at__gt=models.F('start_at')), name='hourly_closure_valid_period')]


class HourlyStay(models.Model):
    # Reuse the payment/invoice/status engine, while keeping timestamp inventory separate.
    booking = models.OneToOneField('booking.Booking', on_delete=models.PROTECT, related_name='hourly_stay')
    package = models.ForeignKey(HourlyPackage, on_delete=models.PROTECT, related_name='stays')
    rate = models.ForeignKey(HourlyRate, on_delete=models.PROTECT, related_name='stays')
    room_type = models.ForeignKey('booking.RoomType', on_delete=models.PROTECT)
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    blocked_until = models.DateTimeField()
    quantity = models.PositiveSmallIntegerField(default=1)
    rate_snapshot = models.JSONField(default=dict)

    class Meta:
        ordering = ['-start_at', '-id']
        constraints = [models.CheckConstraint(condition=Q(end_at__gt=models.F('start_at')), name='hourly_stay_valid_period')]
        indexes = [models.Index(fields=['start_at', 'blocked_until'])]


class HourlyReservation(models.Model):
    stay = models.ForeignKey(HourlyStay, on_delete=models.CASCADE, related_name='reservations')
    physical_room = models.ForeignKey('booking.PhysicalRoom', on_delete=models.PROTECT, related_name='hourly_reservations')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['stay', 'physical_room'], name='hourly_unique_stay_room')]


class HourlyNotification(models.Model):
    booking = models.ForeignKey('booking.Booking', on_delete=models.PROTECT, related_name='hourly_notifications')
    event = models.CharField(max_length=24)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)
    is_deleted = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at', '-id']
