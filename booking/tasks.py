from celery import shared_task
from django.conf import settings

from booking.services import (
    auto_cancel_no_show_reservations,
    ensure_rolling_daily_inventory,
    expire_pending_bookings,
)
import logging
from booking.models import Booking, Hotel, OTABookingNotification
from booking.booking_services.email import send_booking_confirmation_email
from booking.booking_services.sms import (
    PermanentSMSDeliveryError,
)
from booking.integrations.core import CoreClient
from booking.remittance_services import (
    generate_previous_week_remittances,
    refresh_current_week_remittances,
    sync_all_payment_ledgers,
)
logger = logging.getLogger(__name__)


def ota_notification_payload(booking, stored_payload):
    """Add current PMS room assignments to OTA+PMS notification payloads."""
    payload = dict(stored_payload or {})
    if booking.hotel.inventory_mode != Hotel.InventoryMode.PHYSICAL_ROOM:
        return payload

    payload_rooms = [dict(item) for item in payload.get("rooms", [])]
    booking_rooms = list(booking.rooms.all())
    for index, booking_room in enumerate(booking_rooms):
        physical_rooms = [
            {
                "assignment_id": assignment.id,
                "id": assignment.physical_room_id,
                "core_physical_room_id": assignment.physical_room.core_physical_room_id,
                "room_number": assignment.physical_room.room_number,
                "floor": assignment.physical_room.floor,
                "building": assignment.physical_room.building,
                "status": assignment.physical_room.status,
                "assigned_at": assignment.assigned_at.isoformat(),
            }
            for assignment in booking_room.assignments.all()
            if assignment.released_at is None
        ]
        if index < len(payload_rooms):
            payload_rooms[index]["booking_room_id"] = booking_room.id
            payload_rooms[index]["physical_rooms"] = physical_rooms
        else:
            payload_rooms.append({
                "booking_room_id": booking_room.id,
                "room_type_id": booking_room.room_type_id,
                "room_type_name": booking_room.room_type.name,
                "quantity": booking_room.quantity,
                "physical_rooms": physical_rooms,
            })
    payload["rooms"] = payload_rooms
    return payload


def _hotel_booking_notification_contact(booking, field):
    """Return the hotel booking contact provisioned from Core verification."""
    return str((booking.hotel.core_snapshot or {}).get(field) or "").strip()


def queue_booking_confirmation_notifications(booking_id):
    """Persist intent first; a skipped queue publication is recovered by Beat."""
    from booking.notification_delivery import ensure_confirmation_jobs
    booking = Booking.objects.get(pk=booking_id)
    ensure_confirmation_jobs(booking)
    try:
        ota_result = create_and_queue_ota_booking_notification(booking_id, "new")
    except Exception:
        logger.warning('Could not queue OTA push for booking %s', booking.pk)
        ota_result = {"queued": False}
    result = {"ota_notification": ota_result}
    for channel, role, task in (
        ('email', 'guest', send_booking_confirmation_email_task),
        ('email', 'hotel', send_booking_confirmation_email_task),
        ('email', 'visit77', send_booking_confirmation_email_task),
        ('sms', 'guest', send_booking_confirmation_sms_task),
        ('sms', 'hotel', send_booking_confirmation_sms_task),
    ):
        try:
            queued = task.delay(booking_id, role)
            task_id = queued.id
        except Exception:
            logger.warning('Could not queue %s %s for booking %s; pending for Beat', channel, role, booking.pk)
            task_id = None
        result[f'{role}_{channel}_task_id'] = task_id
    return result


def create_and_queue_ota_booking_notification(booking_id, event_type="new"):
    """Persist first; Firebase delivery must never control list visibility."""
    booking = Booking.objects.select_related("hotel").prefetch_related(
        "rooms__room_type",
        "rooms__assignments__physical_room",
    ).get(id=booking_id)
    if booking.source != Booking.Source.OTA:
        return {"skipped": True, "reason": "not_ota"}
    if event_type != 'new' or booking.status not in {
        Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN, Booking.Status.CHECKED_OUT,
    }:
        return {'skipped': True, 'reason': 'confirmation_notifications_only'}
    rooms = list(booking.rooms.all())
    payload = {
        "booking_id": str(booking.id),
        "booking_code": booking.booking_code,
        "reference": booking.reference,
        "status": booking.status,
        "guest_name": booking.contact_name,
        "guest_phone": booking.contact_phone,
        "check_in": booking.check_in.isoformat(),
        "check_out": booking.check_out.isoformat(),
        "nights": booking.nights,
        "adults": sum(room.adults * room.quantity for room in rooms),
        "children": sum(room.children * room.quantity for room in rooms),
        "rooms": [
            {
                "room_type_id": room.room_type_id,
                "room_type_name": room.room_type.name,
                "quantity": room.quantity,
            }
            for room in rooms
        ],
    }
    if booking.hotel.inventory_mode == Hotel.InventoryMode.PHYSICAL_ROOM:
        payload = ota_notification_payload(booking, payload)
    prefix = {"new": "New", "updated": "Updated", "cancelled": "Cancelled"}[event_type]
    body = f"{prefix}: {booking.booking_code}"
    notification = OTABookingNotification.objects.create(
        hotel=booking.hotel,
        booking=booking,
        event_type=event_type,
        body=body,
        payload=payload,
    )
    try:
        delivery_task = send_ota_booking_push_task.delay(notification.id)
        delivery_task_id = delivery_task.id
    except Exception:
        logger.exception(
            "OTA notification %s was stored but Firebase delivery could not be queued.",
            notification.id,
        )
        delivery_task_id = None
    return {
        "notification_id": notification.id,
        "delivery_task_id": delivery_task_id,
    }


@shared_task
def send_ota_booking_push_task(notification_id):
    notification = OTABookingNotification.objects.select_related(
        "hotel", "booking"
    ).get(id=notification_id)
    booking = notification.booking
    if notification.event_type != 'new' or booking.status not in {
        Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN, Booking.Status.CHECKED_OUT,
    }:
        return {'notification_id': notification.id, 'skipped': True,
                'reason': 'confirmation_notifications_only'}
    try:
        delivery = CoreClient().post(
            f"booking-integrations/businesses/{booking.hotel.core_business_id}/ota-notifications/",
            json={
                "event_type": notification.event_type,
                "body": notification.body,
                "notification_id": notification.id,
                "payload": notification.payload,
            },
        )
    except Exception:
        logger.exception("OTA notification %s was stored but Firebase delivery failed.", notification.id)
        delivery = {"sent_devices": 0, "delivery_failed": True}
    return {"notification_id": notification.id, "delivery": delivery}

@shared_task
def expire_booking_holds_task():
    count = expire_pending_bookings()
    return f"Expired {count} booking hold(s)."


@shared_task
def ensure_rolling_daily_inventory_task():
    summary = ensure_rolling_daily_inventory()
    return (
        f"Ensured inventory for {summary['room_types']} room type(s): "
        f"{summary['created']} created, {summary['updated']} updated."
    )


@shared_task
def auto_cancel_no_show_reservations_task():
    count = auto_cancel_no_show_reservations()
    return f"Auto-canceled {count} no-show reservation(s)."


@shared_task
def sync_ota_revenue_ledger_task():
    count = sync_all_payment_ledgers()
    current = refresh_current_week_remittances()
    return (
        f"Synchronized {count} OTA payment ledger record(s) and refreshed "
        f"{len(current)} current-week remittance(s)."
    )


@shared_task
def generate_weekly_ota_remittances_task():
    records = generate_previous_week_remittances()
    return f"Generated {len(records)} scheduled OTA remittance period(s)."



def _send_booking_confirmation_email(booking_id, recipient_type="all"):
    booking = (
        Booking.objects
        .select_related("hotel")
        .prefetch_related(
            "guests", "rooms__room_type", "payments__invoice__lines",
            "payments__invoice__receipts",
        )
        .get(id=booking_id)
    )

    if recipient_type not in {"all", "guest", "hotel", "visit77"}:
        raise ValueError("recipient_type must be all, guest, hotel, or visit77.")

    guest_sent = False
    if recipient_type in {"all", "guest"}:
        guest_sent = send_booking_confirmation_email(booking)

    hotel_sent = False
    hotel_email = _hotel_booking_notification_contact(
        booking, "booking_notification_email"
    )
    guest_emails = {
        str(booking.contact_email or "").strip().lower(),
        *{
            str(email or "").strip().lower()
            for email in booking.guests.values_list("email", flat=True)
        },
    }
    if (
        recipient_type in {"all", "hotel"}
        and booking.source in {Booking.Source.OTA, Booking.Source.HOURLY}
        and hotel_email
        and hotel_email.lower() not in guest_emails
    ):
        hotel_sent = send_booking_confirmation_email(
            booking, recipient_email=hotel_email
        )

    visit77_sent = False
    visit77_email = str(
        getattr(settings, "VISIT77_OTA_NOTIFICATION_EMAIL", "") or ""
    ).strip()
    if (
        recipient_type in {"all", "visit77"}
        and booking.source == Booking.Source.OTA
        and visit77_email
        and visit77_email.lower() not in guest_emails
        and visit77_email.lower() != hotel_email.lower()
    ):
        visit77_sent = send_booking_confirmation_email(
            booking, recipient_email=visit77_email
        )

    if not guest_sent and not hotel_sent and not visit77_sent:
        logger.info(
            "Booking confirmation %s email skipped because booking %s has no recipient email.",
            recipient_type,
            booking.booking_code,
        )

    return bool(guest_sent or hotel_sent or visit77_sent)

def _send_booking_confirmation_sms(booking_id, recipient_type="all"):
    from booking.models import Booking
    from booking.booking_services.email import booking_room_summary
    from booking.booking_services.sms import send_custom_sms, normalize_sms_phone_number

    booking = (
        Booking.objects
        .select_related("hotel")
        .prefetch_related("guests", "rooms__room_type")
        .get(id=booking_id)
    )

    primary_guest = (
        booking.guests
        .filter(is_primary=True)
        .order_by("id")
        .first()
    )

    if not primary_guest:
        primary_guest = booking.guests.order_by("id").first()

    guest_name = (primary_guest.name if primary_guest else "") or booking.contact_name
    phone_no = booking.contact_phone or (
        primary_guest.phone if primary_guest else ""
    )

    booking_url = (
        f"{settings.BOOKING_FRONTEND_URL.rstrip('/')}"
        f"/bookings/{booking.public_token}"
    )
    room_summary = booking_room_summary(booking)
    room_section = f"{room_summary}\n" if room_summary else ""

    from booking.booking_services.stay_display import hourly_confirmation_details
    hourly = hourly_confirmation_details(booking)
    timing = (f"Check-in: {hourly['check_in']}\nStay: {hourly['stay_label']}\n" if hourly
              else f"Check-in: {booking.check_in:%d %b %Y}\nCheck-out: {booking.check_out:%d %b %Y}\n")
    message = (
        f"Your VISIT 77 booking is confirmed.\n"
        f"Booking ID: {booking.booking_code}\n"
        f"Hotel: {booking.hotel.name}\n"
        f"{timing}"
        f"Guest: {guest_name}\n"
        f"{room_section}"
        f"View booking: {booking_url}"
    )

    if recipient_type not in {"all", "guest", "hotel"}:
        raise ValueError("recipient_type must be all, guest, or hotel.")

    guest_phone = str(phone_no or "").strip()
    hotel_phone = ""
    if booking.source in {Booking.Source.OTA, Booking.Source.HOURLY}:
        hotel_phone = _hotel_booking_notification_contact(
            booking, "booking_notification_phone_number"
        )

    recipients = []
    if recipient_type in {"all", "guest"} and guest_phone:
        recipients.append(guest_phone)
    if (
        recipient_type in {"all", "hotel"}
        and hotel_phone
        and normalize_sms_phone_number(hotel_phone) != normalize_sms_phone_number(guest_phone)
    ):
        recipients.append(hotel_phone)

    sent = False
    for recipient in recipients:
        result = send_custom_sms(phone_no=recipient, message=message)
        if result is False or (isinstance(result, dict) and result.get('success') is False):
            raise PermanentSMSDeliveryError('SMS provider reported an unsuccessful send.')
        sent = True
    return sent


@shared_task
def send_booking_confirmation_email_task(booking_id, recipient_type="all"):
    from booking.notification_delivery import send_channel
    return send_channel(booking_id, 'email', recipient_type)


@shared_task
def send_booking_confirmation_sms_task(booking_id, recipient_type="all"):
    from booking.notification_delivery import send_channel
    return send_channel(booking_id, 'sms', recipient_type)


@shared_task(soft_time_limit=240, time_limit=270)
def send_booking_notification_delivery_task(delivery_id):
    from booking.notification_delivery import process_delivery
    return process_delivery(delivery_id)


@shared_task
def recover_pending_booking_notifications_task():
    from booking.notification_delivery import dispatch_pending_notifications
    return dispatch_pending_notifications()



@shared_task(autoretry_for=(OSError,), retry_backoff=True, retry_jitter=True, max_retries=3)
def send_remittance_paid_email_task(remittance_id, paid_at):
    """Notify the configured merchant contact once for this payout."""
    from django.core.exceptions import ValidationError
    from django.core.mail import EmailMessage
    from django.core.validators import validate_email
    from django.db import transaction

    from booking.booking_services.remittance_pdf import render_remittance_statement_pdf
    from booking.models import OTARemittance, OTARemittanceAuditLog
    from booking.remittance_services import hotel_timezone

    with transaction.atomic():
        record = OTARemittance.objects.select_for_update().select_related("hotel").filter(
            pk=remittance_id, status__in=[OTARemittance.Status.PAID, OTARemittance.Status.RECEIVED],
        ).first()
        if not record or not record.paid_at or record.paid_at.isoformat() != paid_at:
            return False
        if record.audit_logs.filter(action="paid_email_sent", metadata__paid_at=paid_at).exists():
            return False

        recipient = str((record.hotel.core_snapshot or {}).get("booking_notification_email") or "").strip()
        try:
            validate_email(recipient)
        except ValidationError:
            logger.info("Remittance %s email skipped because no valid merchant notification email is configured.", remittance_id)
            return False

        def money(amount):
            return f"{record.currency} {amount:,.2f}"

        reference = record.reference or str(record.pk)
        local_paid_at = record.paid_at.astimezone(hotel_timezone(record.hotel))
        payment_reference = (
            f"Payment reference: {record.payment_reference}\n" if record.payment_reference else ""
        )
        message = EmailMessage(
            subject=f"Visit77 remittance paid | {reference}",
            body=(
                f"Dear {record.hotel.name} team,\n\n"
                "Your Visit77 remittance has been marked as paid. "
                "The remittance statement is attached for your records.\n\n"
                f"Statement reference: {reference}\n"
                f"Period covered: {record.period_from:%d %b %Y} to {record.period_to:%d %b %Y}\n"
                f"Payment recorded: {local_paid_at:%d %b %Y, %H:%M %Z}\n"
                f"{payment_reference}\n"
                f"Booking collections: {money(record.gross_booking_amount)}\n"
                f"Released held funds: {money(record.released_held_funds_amount)}\n"
                f"Visit77 commission: {money(record.commission_amount)}\n"
                f"Refunds: {money(record.refund_amount)}\n"
                f"Adjustment: {money(record.adjustment_amount)}\n"
                f"Net payout: {money(record.net_remittance_amount)}\n\n"
                "Please confirm receipt in your hotel dashboard after the funds arrive. "
                "If you have any questions, please include the statement reference when contacting Visit77 support.\n\n"
                "Thank you,\nVisit77 Finance Team"
            ),
            to=[recipient],
        )
        message.attach(f"remittance-{record.pk}.pdf", render_remittance_statement_pdf(record), "application/pdf")
        if message.send() != 1:
            raise OSError(f"Email backend did not send remittance {remittance_id}.")
        OTARemittanceAuditLog.objects.create(
            remittance=record, action="paid_email_sent", actor_name="System",
            metadata={"paid_at": paid_at},
        )
        return True


@shared_task
def apply_upcoming_room_rates_task():
    from booking.room_pricing import apply_due_upcoming_rates
    return {"applied": apply_due_upcoming_rates()}
