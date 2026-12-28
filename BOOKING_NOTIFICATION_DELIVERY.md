# Booking SMS/email send tracking and missed-task recovery

This recovery flow runs once per minute and recovers **pending, not-yet-sent jobs only**. A reported send failure is terminal and is **not retried**, including invalid phone numbers, SMTP errors, gateway failures and transport exceptions. Existing notification task names remain available; their former automatic exception retries have been removed.

## State and recipient isolation

The Booking service stores one `BookingNotificationDelivery` row per booking/channel/recipient role:

- Email: guest, hotel, Visit77.
- SMS: guest, hotel.

Current recipient rules are preserved: hotel and Visit77 copies are for OTA-source bookings, guest copies apply to every supported booking source. Blank or duplicate recipient addresses become `skipped` and do not cause repeated empty sends. Hotel notification contacts come from Core's verified booking-notification fields. Changing a contact does not automatically resend an already sent/failed job.

A normal transition to `confirmed` persists five pending intents in the same database transaction, before any Celery task publication. Booking callbacks can still queue immediate sends. A skipped callback, broker outage, missing queued message, worker downtime, or message acknowledged before a worker starts its send leaves a pending row that Beat can recover. Confirmed bookings whose unrelated fields change later are not treated as new confirmations. Direct SQL `update()` and bulk operations bypass model signals.

| State | Meaning | Automatic behavior |
| --- | --- | --- |
| `pending` | No send has occurred/reported yet | Beat queues it once per minute when due |
| `sending` | One worker has claimed the job | Other workers skip it |
| `sent` | Email backend/SMS gateway accepted the send | Never resend automatically |
| `failed` | Sender reported an exception or explicit rejection | Never retry automatically |
| `skipped` | No eligible recipient, duplicate recipient, or booking no longer eligible | No automatic send |
| `unknown` | Worker disappeared after claiming a send; provider outcome is uncertain | Review required; no blind resend |

`sent_at` records transport acceptance; this does **not** assert inbox/handset delivery or that a person read it. No delivery-receipt webhook is added. A backend returning no send without an exception leaves the row pending for the next minute. All exceptions are recorded as `failed`, not as pending retries.

A unique role key and atomic claim prevent concurrent/repeated tasks from re-sending a known-sent job. A worker that dies while sending can have submitted its request already. After the default five-minute send lease, that row becomes `unknown`; automatically resending it could duplicate a message. A late acknowledgement from the same worker can still resolve it to sent. Exactly-once external delivery is not claimed.

The dispatcher publishes at most 100 pending jobs per run by default. A publication has a one-minute lease; if its task never starts, the next eligible scan can publish it again. Duplicate queued task messages are harmless because workers claim the database row atomically. The dispatcher does not call SMTP/SMS providers itself. If Beat or workers are down, jobs remain stored until those services resume.

## API and admin inspection

```http
GET /api/v1/admin/bookings/{booking_id}/notification-deliveries/
X-Booking-Admin-Key: {{booking_admin_key}}
X-Booking-Business-ID: {{core_business_id}}
```

Uses the Booking UUID, not the public token. Returns `data.booking_id`, `booking_code`, `tracking_started`, `count`, and `results`. Each row includes channel, role, recipient, status, worker execution attempts, `sent_at`, next-attempt/queue/send-lease times, sanitized `last_error`, and creation/update timestamps. No gateway response body or credentials are exposed.

The Django admin also provides a read-only `BookingNotificationDelivery` list with status/channel/role filters.

## Historical bookings

There was no durable send ledger before this feature. The migration does **not** assume that existing confirmed bookings were unsent, and does not send every historical booking again. An empty status list (`tracking_started: false`) means unknown history, not failure.

For a booking that you have independently verified was not sent, inspect the plan first:

```bash
python manage.py recover_booking_notifications \
  --booking-id YOUR-BOOKING-UUID \
  --settings=config.settings.production
```

Default behavior is preview only. To enroll missing intents and queue eligible pending rows:

```bash
python manage.py recover_booking_notifications \
  --booking-id YOUR-BOOKING-UUID --enqueue \
  --settings=config.settings.production
```

Only use `--enqueue` on an untracked historical booking when you know the messages were not sent: past provider acceptance cannot be inferred from absent database history. Tracked sent/failed/skipped/unknown jobs are never reset or resent by this command.

## Deployment

Apply Booking migration **0099** before new API/worker processes handle confirmations. It creates the delivery ledger; no Core migration is needed. Use the existing maintenance/deployment procedure to avoid new-code workers running before the migration.

For the repository's production Compose services, build the updated images, stop the old worker/Beat, migrate, then recreate the API/worker/Beat:

```bash
docker compose -f docker-compose.prod.yml build web celery celery-beat
docker compose -f docker-compose.prod.yml stop celery celery-beat
docker compose -f docker-compose.prod.yml run --rm --no-deps web \
  python manage.py migrate --settings=config.settings.production
docker compose -f docker-compose.prod.yml up -d --no-deps web celery celery-beat
```

For another deployment mechanism, perform the equivalent migration and restart the **Booking service API, Celery worker and Celery Beat**, not just Core's Beat. Worker and Beat must share the same Booking database, broker, queue and settings. Keep one Beat scheduler for this app.

The Beat entry is `recover-unsent-booking-notifications-every-minute`, calling `booking.tasks.recover_pending_booking_notifications_task` each minute. Configuration defaults:

```text
BOOKING_NOTIFICATION_RECOVERY_BATCH_SIZE=100
BOOKING_NOTIFICATION_SEND_LEASE_SECONDS=300
EMAIL_TIMEOUT=30
```

Check the ledger through the API/admin and inspect worker/Beat logs after a new test booking confirms. This change does not send any production messages or deploy services from the development workspace.

## Verification

```bash
../venv/bin/python manage.py test \
  booking.test_notification_delivery booking.test_booking_codes \
  --settings=config.settings.test --noinput
```

Tests mock SMTP/SMS provider calls. Coverage includes transactional enrollment, rollback, skipped queue publication, lost queued tasks, known-sent deduplication, failure exclusion, unsent/no-error recovery, overlapping workers, expired send leases, late acknowledgement, address normalization, cancellation, historical-booking safety and business-scoped inspection.
