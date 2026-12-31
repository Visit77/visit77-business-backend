from django.core.management.base import BaseCommand, CommandError
from booking.models import Booking
from booking.notification_delivery import ensure_confirmation_jobs, dispatch_pending_notifications, ROLES, recipient_for


class Command(BaseCommand):
    help = 'Preview or enroll confirmation sends for a selected booking. Never retries sent/failed/unknown rows.'

    def add_arguments(self, parser):
        parser.add_argument('--booking-id', required=True, help='Booking UUID, not public token.')
        parser.add_argument('--enqueue', action='store_true', help='Persist missing jobs and enqueue pending jobs. Default is preview only.')

    def handle(self, *args, **options):
        try:
            booking = Booking.objects.select_related('hotel').prefetch_related('guests').get(pk=options['booking_id'])
        except Exception as exc:
            raise CommandError('Booking UUID not found.') from exc
        if booking.status not in ('confirmed', 'checked_in', 'checked_out'):
            raise CommandError('Only confirmed/checked-in/checked-out bookings are eligible.')
        tracked = booking.notification_deliveries.exists()
        if not tracked:
            self.stdout.write('No historical send tracking: enrolling may resend messages sent before this feature existed.')
        for channel, roles in ROLES.items():
            for role in roles:
                address = recipient_for(booking, channel, role)
                self.stdout.write(f'{channel}/{role}: {"eligible" if address else "no eligible recipient"}')
        if not options['enqueue']:
            self.stdout.write('Preview only. Use --enqueue to enroll and queue pending jobs.')
            return
        ensure_confirmation_jobs(booking)
        result = dispatch_pending_notifications(booking_id=booking.pk)
        self.stdout.write(self.style.SUCCESS(str(result)))
