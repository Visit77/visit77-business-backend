from datetime import timedelta
import json
from django.core.management.base import CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from booking.models import Hotel, OTARemittance, OTARemittanceItem, OTARemittanceAuditLog
from booking.remittance_services import (current_week_period, hotel_timezone,
    payout_periods_for_week, generate_weekly_remittance, sync_all_payment_ledgers)
from booking.management.commands.set_three_times_weekly_remittances import Command as ScheduledPayoutCommand


class Command(ScheduledPayoutCommand):
    help = 'Switch OTA/OTA+PMS hotels to weekday payouts. Default: next Monday; --immediate: rebuild unreviewed current-week statements now.'
    target_option = Hotel.RemittancePayoutOption.FIVE_TIMES_WEEKLY
    defer_to_next_week = True

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument('--immediate', action='store_true',
            help='Apply the five-times-weekly schedule to the current week, preserving checked/paid/adjusted statements.')

    def handle(self, *args, **options):
        self.immediate = options['immediate']
        if self.immediate and options['apply']:
            # All selected hotels switch or none do; never silently defer one.
            try:
                with transaction.atomic():
                    return super().handle(*args, **options)
            except CommandError as exc:
                raise CommandError(f'Immediate cutover rolled back for all selected hotels: {exc}') from exc
        return super().handle(*args, **options)

    @transaction.atomic
    def update_hotel(self, hotels, hotel_id, *, apply):
        if not getattr(self, 'immediate', False):
            return super().update_hotel(hotels, hotel_id, apply=apply)
        hotel = (hotels.select_for_update() if apply else hotels).get(pk=hotel_id)
        today = timezone.now().astimezone(hotel_timezone(hotel)).date()
        week_from, week_to = current_week_period(today)
        rows = OTARemittance.objects.filter(hotel=hotel,
            period_from__lte=week_to, period_to__gte=week_from)
        if apply:
            list(rows.select_for_update().values_list('pk', flat=True))
        safe = Q(status__in=['accruing', 'pending'], adjustment_amount=0, adjustment_note='',
            payment_reference='', payment_receipt='', period_from__gte=week_from,
            period_to__lte=week_to, checked_at__isnull=True, paid_at__isnull=True,
            received_at__isnull=True, checked_by__isnull=True, paid_by__isnull=True,
            received_by__isnull=True)
        reviewed_ids = rows.filter(audit_logs__action__in=['paid', 'received', 'checked']).values_list('id', flat=True)
        rebuildable = rows.filter(safe).exclude(pk__in=reviewed_ids)
        protected_ids = list(rows.exclude(pk__in=rebuildable.values('pk')).values_list('pk', flat=True))
        # Money without ledger links cannot safely be allocated into daily buckets.
        if rows.filter(items__isnull=True).exclude(gross_booking_amount=0,
            released_held_funds_amount=0, net_remittance_amount=0, tax_amount=0,
            service_charge_amount=0, refund_amount=0, commission_amount=0).exists():
            raise CommandError(f'Business {hotel.core_business_id}: a current-week statement has amounts but no ledger items; repair its ledger links before immediate cutover.')
        prior_option = hotel.remittance_payout_option_for(week_from - timedelta(days=1))
        setting_changed = (hotel.remittance_payout_option != self.target_option or
            hotel.remittance_payout_option_for(week_from) != self.target_option)
        hotel.remittance_payout_option = self.target_option
        if setting_changed:
            hotel.previous_remittance_payout_option = prior_option
            hotel.remittance_payout_effective_date = week_from
        periods = payout_periods_for_week(hotel, week_from)
        desired = set(periods)
        rebuild = [row for row in rebuildable if (row.period_from, row.period_to) not in desired]
        ids = [row.pk for row in rebuild]
        if not apply:
            self.stdout.write(f'WOULD UPDATE NOW {hotel.core_business_id}: effective={week_from}, rebuild={ids}, preserve={protected_ids}')
            return 'would update'
        if setting_changed:
            hotel.save(update_fields=['previous_remittance_payout_option',
                'remittance_payout_option', 'remittance_payout_effective_date'])
        sync_all_payment_ledgers(hotel=hotel)
        ledger_ids = set(OTARemittanceItem.objects.filter(remittance_id__in=ids).values_list('ledger_entry_id', flat=True))
        previous = json.loads(json.dumps([{'id': row.pk, 'reference': row.reference,
            'period_from': row.period_from, 'period_to': row.period_to, 'status': row.status,
            'gross': row.gross_booking_amount, 'net': row.net_remittance_amount,
            'audit_logs': list(row.audit_logs.values('action', 'actor_name', 'metadata', 'created_at'))}
            for row in rebuild], cls=DjangoJSONEncoder))
        rows.filter(pk__in=ids).delete()
        generated = []
        for start, end in periods:
            if start <= today:
                result = generate_weekly_remittance(hotel, start, end, accruing=end >= today)
                if result:
                    generated.append(result)
        reassigned = set(OTARemittanceItem.objects.filter(ledger_entry_id__in=ledger_ids,
            remittance__hotel=hotel).values_list('ledger_entry_id', flat=True))
        if ledger_ids != reassigned:
            raise CommandError(f'Business {hotel.core_business_id}: not all original ledger items were reassigned.')
        if ids or setting_changed:
            for record in generated:
                OTARemittanceAuditLog.objects.create(remittance=record,
                    action='payout_schedule_rebuilt', actor_name='System', metadata={
                        'immediate': True, 'effective_date': str(week_from),
                        'previous_remittances': previous, 'preserved_remittance_ids': protected_ids})
        self.stdout.write(f'UPDATED NOW {hotel.core_business_id}: effective={week_from}, rebuilt={ids}, preserved={protected_ids}')
        return 'updated' if setting_changed or ids else 'already set'
