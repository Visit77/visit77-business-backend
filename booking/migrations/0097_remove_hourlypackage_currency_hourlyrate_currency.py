from django.db import migrations, models


def flush_deferred_constraints(schema_editor):
    # Data updates must finish their deferred FK checks before schema changes.
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute('SET CONSTRAINTS ALL IMMEDIATE')


def copy_currency_to_rates(apps, schema_editor):
    Rate = apps.get_model('booking', 'HourlyRate')
    Package = apps.get_model('booking', 'HourlyPackage')
    db = schema_editor.connection.alias
    for package in Package.objects.using(db).all().iterator():
        Rate.objects.using(db).filter(package_id=package.pk).update(currency=package.currency)
    flush_deferred_constraints(schema_editor)


def copy_currency_to_packages(apps, schema_editor):
    Rate = apps.get_model('booking', 'HourlyRate')
    Package = apps.get_model('booking', 'HourlyPackage')
    db = schema_editor.connection.alias
    for package in Package.objects.using(db).all().iterator():
        rate = Rate.objects.using(db).filter(package_id=package.pk).order_by('id').first()
        if rate:
            Package.objects.using(db).filter(pk=package.pk).update(currency=rate.currency)
    flush_deferred_constraints(schema_editor)


class Migration(migrations.Migration):
    dependencies = [('booking', '0096_hotel_hourly_package_sequence_and_more')]
    operations = [
        migrations.AddField(model_name='hourlyrate', name='currency', field=models.CharField(default='MMK', max_length=3)),
        migrations.RunPython(copy_currency_to_rates, copy_currency_to_packages),
        migrations.RemoveField(model_name='hourlypackage', name='currency'),
    ]
