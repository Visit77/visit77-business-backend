"""Monotonic package names, independently allocated for each hotel."""
from django.db import transaction


def package_name(number):
    if number < 1:
        raise ValueError('Package sequence must be positive.')
    repeats, letter = divmod(number - 1, 26)
    if repeats >= 100:
        from rest_framework.exceptions import ValidationError
        raise ValidationError('Hourly package name sequence is exhausted.')
    return 'Time Slot Package ' + chr(ord('A') + letter) * (repeats + 1)


@transaction.atomic
def seed_default_packages(hotel):
    from booking.models import Hotel, HourlyPackage
    locked = Hotel.objects.select_for_update().get(pk=hotel.pk)
    if locked.hourly_package_sequence:
        return
    HourlyPackage.objects.create(hotel=locked)
    HourlyPackage.objects.create(hotel=locked)
    hotel.hourly_package_sequence = 2
