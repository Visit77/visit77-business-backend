from django.db import migrations, models


def copy_currency_to_rates(apps, schema_editor):
    Rate = apps.get_model('booking', 'HourlyRate')
    Package = apps.get_model('booking', 'HourlyPackage')
    db = schema_editor.connection.alias
    for package in Package.objects.using(db).all().iterator():
        Rate.objects.using(db).filter(package_id=package.pk).update(currency=package.currency)


def copy_currency_to_packages(apps, schema_editor):
    Rate = apps.get_model('booking', 'HourlyRate')
    Package = apps.get_model('booking', 'HourlyPackage')
    db = schema_editor.connection.alias
    for package in Package.objects.using(db).all().iterator():
        rate = Rate.objects.using(db).filter(package_id=package.pk).order_by('id').first()
        if rate:
            Package.objects.using(db).filter(pk=package.pk).update(currency=rate.currency)


class Migration(migrations.Migration):
    dependencies = [('booking', '0096_hotel_hourly_package_sequence_and_more')]
    operations = [
        migrations.AddField(model_name='hourlyrate', name='currency', field=models.CharField(default='MMK', max_length=3)),
        migrations.RunPython(copy_currency_to_rates, copy_currency_to_packages),
        migrations.RemoveField(model_name='hourlypackage', name='currency'),
    ]
