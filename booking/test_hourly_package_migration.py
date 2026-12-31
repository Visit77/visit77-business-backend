from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class HourlyPackageBackfillTests(TransactionTestCase):
    def test_existing_configurations_survive_default_backfill(self):
        before = ('booking', '0095_hourlynotification')
        after = ('booking', '0096_hotel_hourly_package_sequence_and_more')
        executor = MigrationExecutor(connection)
        executor.migrate([before])
        try:
            old = executor.loader.project_state([before]).apps
            Hotel = old.get_model('booking', 'Hotel')
            Package = old.get_model('booking', 'HourlyPackage')
            Rate = old.get_model('booking', 'HourlyRate')
            h = Hotel.objects.create(core_business_id=771,document_code='MIG1',name='Existing')
            empty = Hotel.objects.create(core_business_id=772,document_code='MIG2',name='No packages')
            p = Package.objects.create(hotel=h,name='Old custom name',currency='USD')
            rate = Rate.objects.create(package=p,kind='hourly',available_24_hours=True,prices=[{'hours':3,'price':'20000'}])
            executor = MigrationExecutor(connection)
            executor.migrate([after])
            new = executor.loader.project_state([after]).apps
            NewPackage = new.get_model('booking','HourlyPackage')
            NewHotel = new.get_model('booking','Hotel')
            self.assertEqual(list(NewPackage.objects.filter(hotel_id=h.pk).order_by('id').values_list('name',flat=True)),
                ['Time Slot Package A','Time Slot Package B'])
            self.assertEqual(NewPackage.objects.get(pk=p.pk).sequence_number,1)
            self.assertEqual(new.get_model('booking','HourlyRate').objects.get(pk=rate.pk).package_id,p.pk)
            self.assertEqual(NewHotel.objects.get(pk=h.pk).hourly_package_sequence,2)
            self.assertEqual(NewPackage.objects.filter(hotel_id=empty.pk).count(),2)
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes())
            from booking.models import HourlyRate
            self.assertEqual(HourlyRate.objects.get(pk=rate.pk).currency,'USD')
        finally:
            MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
