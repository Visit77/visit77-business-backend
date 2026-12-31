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
