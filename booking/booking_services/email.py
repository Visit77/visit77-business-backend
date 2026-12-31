# booking/services/email.py

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.contrib.staticfiles import finders
from django.template.loader import render_to_string
from email.mime.image import MIMEImage
from urllib.parse import quote_plus
from decimal import Decimal
import json

from booking.booking_services.receipt import ensure_receipt_pdf
from booking.models import Payment
from booking.money_display import format_money
from booking.booking_services.stay_display import hourly_confirmation_details


VISIT77_LOGO_CID = "visit77-logo"
VISIT77_LOGO_STATIC_PATH = "booking/images/visit77-logo.png"


def _attach_visit77_logo(email):
    logo_path = finders.find(VISIT77_LOGO_STATIC_PATH)
    if not logo_path:
        raise FileNotFoundError(f"Email logo not found: {VISIT77_LOGO_STATIC_PATH}")
    with open(logo_path, "rb") as logo_file:
        logo = MIMEImage(logo_file.read(), _subtype="png")
    logo.add_header("Content-ID", f"<{VISIT77_LOGO_CID}>")
    logo.add_header("Content-Disposition", "inline", filename="visit77-logo.png")
    email.attach(logo)


def booking_room_summary(booking):
    """Return one quantity-totalled line per room type for confirmations."""
    hourly = hourly_confirmation_details(booking)
    if hourly:
        return hourly["room_summary"]
    room_quantities = {}
    for booking_room in booking.rooms.all():
        room_type_name = booking_room.room_type.name
        room_quantities[room_type_name] = (
            room_quantities.get(room_type_name, 0) + booking_room.quantity
        )
    return "\n".join(
        f"Room: {room_type_name} x {quantity}"
        for room_type_name, quantity in room_quantities.items()
    )


def _contact_values(value):
    """Normalize Core contact arrays stored as JSON strings and legacy scalars."""
    if isinstance(value, (list, tuple)):
        values = value
    else:
        raw_value = str(value or "").strip()
        if not raw_value:
            return []
        try:
            decoded = json.loads(raw_value)
            values = decoded if isinstance(decoded, list) else [decoded]
        except (TypeError, ValueError):
            values = [raw_value]
    return list(dict.fromkeys(
        str(item).strip() for item in values if str(item or "").strip()
    ))


def _hotel_phone_numbers(value):
    return _contact_values(value)


def _hotel_map_url(hotel, hotel_snapshot):
    latitude = str(hotel_snapshot.get("latitude") or "").strip()
    longitude = str(hotel_snapshot.get("longitude") or "").strip()
    map_query = (
        f"{latitude},{longitude}"
        if latitude and longitude
        else (hotel.address or hotel.name)
    )
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(map_query)}"


def _booking_cancellation_policy(snapshot):
    """Return the first effective rate-plan policy from a booking snapshot."""
    if not isinstance(snapshot, dict):
        return {}
    if snapshot.get("type"):
        return snapshot
    return next(
        (policy for policy in snapshot.values() if isinstance(policy, dict) and policy),
        {},
    )


def build_booking_confirmation_context(booking, primary_guest):
    rooms = list(booking.rooms.select_related("room_type").all())
    invoice = booking.invoices.prefetch_related("lines").order_by("issued_at", "id").first()
    line_totals = {}
    service_charge_total = Decimal("0")
    if invoice:
        for line in invoice.lines.all():
            line_type = (line.metadata or {}).get("line_type", "other")
            line_totals[line_type] = line_totals.get(line_type, Decimal("0")) + line.total
            if line_type == "invoice_service_charge" or (
                line_type in {"ota_other_charge", "invoice_other_charge"}
                and line.description.strip().casefold() == "service charge"
            ):
                service_charge_total += line.total
    extra_bed_total = line_totals.get("extra_bed", Decimal("0"))
    room_charge_total = line_totals.get("room", Decimal("0")) + line_totals.get("hourly_room", Decimal("0"))
    additional_charge_total = (
        max(
            invoice.subtotal
            - room_charge_total
            - extra_bed_total
            - service_charge_total,
            Decimal("0"),
        )
        if invoice else booking.add_on_total
    )
    room_details = " • ".join(
        f"{room.room_type.name} x {room.quantity}" for room in rooms
    ) or "-"
    occupancy = " • ".join(
        f"{room.adults} Adult(s), {room.children} Child(ren)" for room in rooms
    ) or "-"
    meals = []
    for room in rooms:
        for meal in room.meal_plan_snapshots or []:
            if meal.get("name"):
                meals.append(meal["name"])
        if (room.breakfast_snapshot or {}).get("selected"):
            meals.append("Breakfast")
    meals = list(dict.fromkeys(meals))
    hotel_snapshot = booking.hotel.core_snapshot or {}
    check_in_out_policy = hotel_snapshot.get("hotel_check_in_out_policy") or {}
    # Core projects the active Merchant Verification contact into these fields.
    # Do not mix in legacy business/main-branch or Visit77 issuer contacts.
    hotel_emails = _contact_values(hotel_snapshot.get("email"))
    hotel_image = booking.hotel.cover_image_url or hotel_snapshot.get("cover_image_url") or ""
    booking_url = f"{settings.BOOKING_FRONTEND_URL.rstrip('/')}/bookings/{booking.public_token}"
    policy = _booking_cancellation_policy(booking.cancellation_policy_snapshot)
    policy_name = policy.get("name") or {
        "non_refundable": "Non-Refundable",
        "full_refund": "Fully Refund",
        "free_full_refund": "Fully Refund",
        "partial_refund": "Partial Refund",
    }.get(policy.get("type"), "Cancellation Terms")
    policy_description = (
        policy.get("description")
        or "Please contact the hotel for detailed cancellation terms."
    )
    verification = hotel_snapshot.get("merchant_verification") or {}
    hotel_phones = _hotel_phone_numbers([
        verification.get("reception_phone_one"),
        verification.get("reception_phone_two"),
    ]) or _hotel_phone_numbers(booking.hotel.phone)
    hourly = hourly_confirmation_details(booking)
    context = {
        "is_hourly": bool(hourly),
        "property_name": booking.hotel.name,
        "property_address": booking.hotel.address or "-",
        "hotel_img_url": hotel_image,
        "hotel_phones": hotel_phones,
        "hotel_phone": hotel_phones[0] if hotel_phones else "",
        "hotel_emails": hotel_emails,
        "hotel_email": hotel_emails[0] if hotel_emails else "",
        "map_url": _hotel_map_url(booking.hotel, hotel_snapshot),
        "check_in_date": booking.check_in.strftime("%d %b %Y, %A"),
        "check_in_time": (
            f"After {booking.hotel.check_in_time.strftime('%I:%M %p')}"
            if check_in_out_policy.get("check_in_time") and booking.hotel.check_in_time
            else ""
        ),
        "check_out_date": booking.check_out.strftime("%d %b %Y, %A"),
        "check_out_time": (
            f"Before {booking.hotel.check_out_time.strftime('%I:%M %p')}"
            if check_in_out_policy.get("check_out_time") and booking.hotel.check_out_time
            else ""
        ),
        "room_details": room_details,
        "occupancy": occupancy,
        "guest_name": primary_guest.name or booking.contact_name,
        "meal_info": ", ".join(meals) if meals else "No meal selected",
        "special_requests": booking.special_request or "None",
        "room_charge": format_money(
            room_charge_total if invoice else booking.room_total,
            booking.currency,
        ),
        "additional_charges": format_money(
            additional_charge_total,
            booking.currency,
        ),
        "extra_bed": format_money(extra_bed_total, booking.currency),
        "service_charges": format_money(
            service_charge_total if invoice else booking.service_charge_total,
            booking.currency,
        ),
        "taxes": format_money(invoice.tax_total if invoice else booking.tax_total, booking.currency),
        "has_invoice_discount": (invoice.discount_total if invoice else booking.discount_total) > 0,
        "discount": format_money(invoice.discount_total if invoice else booking.discount_total, booking.currency),
        "coupon_discounts": [
            {"name": item["name"], "amount": format_money(item["amount"], booking.currency)}
            for item in booking.coupon_discounts
        ] if (invoice.coupon_discount_amount if invoice else booking.coupon_discount_amount) else [],
        "total_price": format_money(
            invoice.total if invoice else booking.grand_total,
            booking.currency,
        ),
        "booking_code": booking.booking_code,
        "booking_url": booking_url,
        "policy_name": policy_name,
        "policy_description": policy_description,
    }

    if hourly:
        context.update({key: hourly[key] for key in ("check_in_date", "check_in_time", "room_details", "stay_label", "stay_time_range", "stay_type_label")})
    return context


def send_booking_confirmation_email(booking, recipient_email=None):
    primary_guest = booking.guests.filter(is_primary=True).first()

    if not primary_guest:
        primary_guest = booking.guests.order_by("id").first()

    if not primary_guest:
        from types import SimpleNamespace
        primary_guest = SimpleNamespace(name=booking.contact_name, email=booking.contact_email)

    recipient_email = recipient_email or booking.contact_email or primary_guest.email

    if not recipient_email:
        return

    guest_name = primary_guest.name or booking.contact_name

    booking_url = f"{settings.BOOKING_FRONTEND_URL.rstrip('/')}/bookings/{booking.public_token}"

    subject = "Booking Confirmation with VISIT 77"
    room_summary = booking_room_summary(booking)
    room_section = f"\n\n{room_summary}" if room_summary else ""

    hourly = hourly_confirmation_details(booking)
    timing = (f"Check-in: {hourly['check_in']}\n\nStay: {hourly['stay_text']}" if hourly
              else f"Check-in: {booking.check_in}\n\nCheck-out: {booking.check_out}")
    message = f"""
Booking Confirmation with VISIT 77

Booking ID: {booking.booking_code}

Hotel: {booking.hotel.name}

{timing}

Guest: {guest_name}
{room_section}

View booking: {booking_url}
""".strip()

    html_message = render_to_string(
        "emails/booking_confirmation.html",
        build_booking_confirmation_context(booking, primary_guest),
    )
    email = EmailMultiAlternatives(
        subject=subject,
        body=message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[recipient_email],
    )
    email.mixed_subtype = "related"
    email.attach_alternative(html_message, "text/html")
    _attach_visit77_logo(email)
    latest_receipt = booking.payments.filter(
        status__in=[Payment.Status.PAID, Payment.Status.PARTIALLY_REFUNDED],
        receipt_number__isnull=False,
    ).order_by("-paid_at", "-created_at").first()
    if latest_receipt:
        latest_receipt = ensure_receipt_pdf(latest_receipt)
        with latest_receipt.receipt_pdf.open("rb") as receipt_file:
            email.attach(
                f"{latest_receipt.receipt_number}.pdf",
                receipt_file.read(),
                "application/pdf",
            )
    return bool(email.send(fail_silently=False))
