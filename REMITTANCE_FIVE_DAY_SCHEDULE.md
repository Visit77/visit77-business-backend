# Monday-Friday remittance payouts

New hotels default to `five_times_weekly`. Its five covered periods per week
are Monday, Tuesday, Wednesday, Thursday, and Friday-Sunday. Finalization and
payment-list dates are:

| Revenue covered | Payout date |
|---|---|
| Monday | Tuesday |
| Tuesday | Wednesday |
| Wednesday | Thursday |
| Thursday | Friday |
| Friday-Sunday | Following Monday |

The existing finalizer task now runs Monday-Friday at its existing 00:10
Celery timezone setting. Five-times-weekly hotels are skipped by the scheduled
finalizer on Saturday/Sunday, including manual calls. Weekend revenue keeps
accruing in one Friday-Sunday statement. Daily ledger sync/hold-release rules
are retained. Payment lists/details/exports retain their existing period-end +
one-day mapping; the weekend statement ends Sunday, so it is payable Monday.

Paid/received visibility remains 24 hours (`paid_display_hours: 24`). No retention,
commission, amount, paid timestamp or payment-action behavior was changed.
Historical explicit weekly, twice-weekly and three-times-weekly options remain
supported. Already issued/paid statements are not repartitioned by deployment.

## Existing hotels: safe cutover

Deploy all Booking code, run migrations (including 0103), then preview:

```bash
python manage.py set_five_times_weekly_remittances --settings=config.settings.production
```

Apply to OTA/OTA+PMS hotels:

```bash
python manage.py set_five_times_weekly_remittances --apply --settings=config.settings.production
```

Or add `--business-id 7536` to limit preview/apply to one business. The command
stores `five_times_weekly` as the target with next Monday as its effective date,
retaining the old option until then. Repeating it does not duplicate changes.
It does not delete/rebuild current or paid statements. New hotel defaults alone
do not alter existing rows; this command is needed to convert existing hotels.
PMS-only/free hotels are not converted. Restart Booking API, Celery workers and
Beat with the release so they all understand the new option and weekday schedule.

Superadmin payout-option choices, list filtering (`payout_option=five_times_weekly`)
and payout facet counts now include the new option. Normal payout-option API
safeguards for finalized current periods remain.

## Apply immediately to the current week

Deploy the updated command, then run:

```bash
python manage.py set_five_times_weekly_remittances \
  --immediate --apply --settings=config.settings.production
```

This covers all OTA/OTA+PMS hotels, including those whose target is already
`five_times_weekly` but whose effective date is still next Monday. PMS-only/free
hotels have no OTA remittance schedule to convert. No new migration is required.
For a read-only preview omit `--apply`; add `--business-id 9604` to inspect or
apply one hotel. Without `--immediate`, the existing next-Monday behavior remains.

Immediate mode makes the current week's Monday the effective date so both
`payout_periods_for_week` and current-day calculations use the five-period plan.
Unreviewed/unadjusted current-week pending/accruing multi-day records are rebuilt
into Mon/Tue/Wed/Thu daily records and one Friday-Sunday record. Completed days
are pending now; the current period is accruing. Thus Dec 30 collections become
a Dec 30 pending statement on Dec 31, rather than waiting for a Dec 30-31 period
to close. An existing future-effective target no longer causes an early skip.

Checked, paid, received, adjusted or payment-marked statements are preserved,
as are prior-week records. Their existing ledger assignments remain reserved;
new statements cannot claim those entries again. Original rebuilt references,
periods, monetary totals and audit history are copied into new statement audit
metadata. The command verifies that all released ledger items are reassigned.
Repeating the command preserves already correct daily statement IDs.

All selected hotels are updated in one transaction. Nonzero current-week
statements without ledger links cause an explicit error and rollback instead
of silently deferring that hotel or inventing allocations. Run a preview to
identify any such data requiring repair. This command generates accounting
statements only; it does not pay hotels or submit transfers. Existing 24-hour
paid visibility and Test City list filters remain unchanged.
