from io import BytesIO
from zoneinfo import ZoneInfo
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape
from urllib.parse import urlparse
import json
import re

import httpx

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, Paragraph as ReportLabParagraph, SimpleDocTemplate, Spacer, Table, TableStyle

from booking.models import Invoice, Payment
from booking.money_display import format_money as _money


DOCUMENT_FONT = "NotoSansMyanmar"
DOCUMENT_FONT_BOLD = "NotoSansMyanmar-Bold"
PDF_RENDER_VERSION = 14
MYANMAR_TEXT_RE = re.compile(r"[\u1000-\u109f\uaa60-\uaa7f\ua9e0-\ua9ff]")


def _register_document_fonts():
    """Register embedded Unicode fonts used by invoice and receipt PDFs."""
    if DOCUMENT_FONT not in pdfmetrics.getRegisteredFontNames():
        font_dir = Path(__file__).resolve().parents[1] / "static" / "booking" / "fonts"
        pdfmetrics.registerFont(TTFont(
            DOCUMENT_FONT,
            str(font_dir / "NotoSansMyanmar-Regular.ttf"),
            shapable=True,
        ))
        pdfmetrics.registerFont(TTFont(
            DOCUMENT_FONT_BOLD,
            str(font_dir / "NotoSansMyanmar-Bold.ttf"),
            shapable=True,
        ))
        pdfmetrics.registerFontFamily(
            DOCUMENT_FONT,
            normal=DOCUMENT_FONT,
            bold=DOCUMENT_FONT_BOLD,
            italic=DOCUMENT_FONT,
            boldItalic=DOCUMENT_FONT_BOLD,
        )


def Paragraph(text, style, *args, **kwargs):
    """Use the embedded shaping font only when a paragraph contains Myanmar."""
    if MYANMAR_TEXT_RE.search(str(text)):
        style = style.clone(f"{style.name}-Myanmar")
        style.fontName = DOCUMENT_FONT
        style.shaping = True
    return ReportLabParagraph(text, style, *args, **kwargs)


def _percentage_label(value):
    """Format configured percentages without unnecessary trailing zeroes."""
    try:
        return format(Decimal(str(value or 0)).normalize(), "f")
    except Exception:
        return str(value or 0)


def _charge_display_rows(line, currency):
    """Render a charge as a title row followed by its calculation row."""
    metadata = line.get("metadata") or {}
    display_title = str(metadata.get("display_title") or "").strip()
    display_description = str(metadata.get("display_description") or "").strip()
    if metadata.get('rate_type') in {'hourly', 'day', 'night'}:
        from booking.hourly_booking_pricing import room_charge_description
        display_description = room_charge_description(dict(metadata,
            quantity=line.get('quantity', 1), unit_price=line.get('unit_price', 0), currency=currency)) or display_description
    # Reformat historical display rates without changing saved financial amounts.
    display_description = re.sub(
        rf"{re.escape(currency)}\s+(-?\d[\d,]*(?:\.\d+)?)",
        lambda match: _money(match.group(1).replace(',', ''), currency),
        display_description,
    )
    if display_title:
        # Existing invoice snapshots can contain a unit rate rounded by the old
        # formatter. Recover the rate from the exact total for standard rows.
        match = re.fullmatch(r'(\d+(?:\.\d+)?) x (\d+) Nights? x MMK [\d,.]+', display_description)
        if str(currency).upper() == 'MMK' and match:
            quantity, nights = (Decimal(value) for value in match.groups())
            if quantity and nights:
                unit_price = Decimal(str(line.get('total') or 0)) / (quantity * nights)
                display_description = f'{quantity} x {nights} Night{"s" if nights != 1 else ""}'
                if unit_price == unit_price.to_integral_value() or quantity * nights == 1:
                    display_description += f' x {_money(unit_price, currency)}'
        return [
            (f"<b>{escape(display_title)}</b>", ""),
            (
                escape(display_description) if display_description else "-",
                _money(line.get("total"), currency),
            ),
        ]

    description = str(line.get("description") or "Charge").strip()
    total = Decimal(str(line.get("total") or 0))
    quantity = Decimal(str(line.get("quantity") or 1))
    parts = [part.strip() for part in re.split(r"\s+[x×]\s+", description) if part.strip()]

    title_text = parts[0] if parts else description
    detail_parts = parts[1:]
    factors = []
    for part in detail_parts:
        match = re.match(r"^(\d+(?:\.\d+)?)\b", part)
        if match:
            factors.append(Decimal(match.group(1)))

    divisor = Decimal("1")
    for factor in factors:
        divisor *= factor
    if not detail_parts:
        divisor = quantity if quantity else Decimal("1")
        detail_parts = [_percentage_label(quantity)]
    if not divisor:
        divisor = Decimal("1")

    unit_price = total / divisor
    calculation = " x ".join([*detail_parts, _money(unit_price, currency)])
    return [
        (f"<b>{escape(title_text)}</b>", ""),
        (escape(calculation), _money(total, currency)),
    ]


def _hotel_address(hotel):
    snapshot = hotel.core_snapshot or {}
    value = (
        snapshot.get("address_info")
        or snapshot.get("address")
        or hotel.address
    )
    return ", ".join(_contact_values(value))


def _hotel_phone(hotel):
    snapshot = hotel.core_snapshot or {}
    verification = snapshot.get("merchant_verification") or {}
    phones = _contact_values([
        verification.get("reception_phone_one"),
        verification.get("reception_phone_two"),
    ])
    if not phones:
        phones = _contact_values(snapshot.get("phone") or snapshot.get("phone_no") or hotel.phone)
    return ", ".join(dict.fromkeys(phones))


def _hotel_email(hotel):
    snapshot = hotel.core_snapshot or {}
    # The synced `email` field is the active Merchant Verification business
    # contact. Booking-notification contacts are delivery recipients, not
    # document hotel information.
    value = snapshot.get("email") or ""
    return ", ".join(_contact_values(value))


def _contact_values(value):
    """Flatten contact/address values and hide empty JSON-list placeholders."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text[:1] in {"[", "{"}:
            try:
                return _contact_values(json.loads(text))
            except (json.JSONDecodeError, TypeError):
                pass
        return [text]
    if isinstance(value, dict):
        values = value.values()
    elif isinstance(value, (list, tuple, set)):
        values = value
    else:
        values = [value]
    flattened = []
    for item in values:
        flattened.extend(_contact_values(item))
    return flattened


def _hotel_logo(logo_url):
    """Load only Visit77-hosted hotel branding; fall back safely on any error."""
    if not logo_url:
        return None
    parsed = urlparse(str(logo_url))
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not (
        hostname == "visit77.com" or hostname.endswith(".visit77.com")
    ):
        return None
    try:
        response = httpx.get(str(logo_url), timeout=3, follow_redirects=True)
        response.raise_for_status()
        final_hostname = (urlparse(str(response.url)).hostname or "").lower()
        if not (
            final_hostname == "visit77.com"
            or final_hostname.endswith(".visit77.com")
        ):
            return None
        content = response.content
        if not content or len(content) > 2 * 1024 * 1024:
            return None
        image_width, image_height = ImageReader(BytesIO(content)).getSize()
        scale = min((40 * mm) / image_width, (15 * mm) / image_height)
        return Image(
            BytesIO(content),
            width=image_width * scale,
            height=image_height * scale,
        )
    except (httpx.HTTPError, OSError, ValueError):
        return None


def _snapshot_json_value(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _snapshot_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_snapshot_json_value(item) for item in value]
    return value


def _build_document_snapshot(
    *, booking, invoice, payment=None, pending_charge_groups=None,
):
    """Build the shared immutable data used to render invoices and receipts."""
    is_pms = booking.source == booking.Source.PMS
    primary_guest = next(
        (guest for guest in booking.guests.all() if guest.is_primary),
        next(iter(booking.guests.all()), None),
    )
    room_charge = Decimal("0")
    extra_bed_charge = Decimal("0")
    additional_charge = Decimal("0")
    lines = []
    if invoice:
        for line in invoice.lines.all():
            line_type = (line.metadata or {}).get("line_type", "other")
            if line_type == "room":
                room_charge += line.total
            elif line_type == "extra_bed":
                extra_bed_charge += line.total
            elif line_type not in {
                "service_fee", "invoice_service_charge", "adjustment", "rounding",
            }:
                additional_charge += line.total
            lines.append({
                "description": line.description,
                "quantity": str(line.quantity),
                "unit_price": str(line.unit_price),
                "total": str(line.total),
                "line_type": line_type,
                "metadata": line.metadata or {},
            })
    paid_before = Decimal("0")
    if invoice:
        paid_before = sum(
            (
                item.amount - item.refunded_amount
                for item in invoice.receipts.all()
                if (payment is None or item.pk != payment.pk)
                and item.status in {Payment.Status.PAID, Payment.Status.PARTIALLY_REFUNDED}
            ),
            Decimal("0"),
        )
    payment_amount = payment.amount if payment is not None else paid_before
    amount_applied = paid_before + payment_amount if payment is not None else paid_before
    remaining = max((invoice.total if invoice else booking.grand_total) - amount_applied, Decimal("0"))
    grouped_rooms = {}
    for room in booking.rooms.all():
        room_key = room.room_type_id
        if room_key not in grouped_rooms:
            grouped_rooms[room_key] = {
                "room_type": room.room_type.name,
                "quantity": 0,
                "extra_beds": 0,
            }
        grouped_rooms[room_key]["quantity"] += room.quantity
        grouped_rooms[room_key]["extra_beds"] += room.extra_beds
    adjustment_total = sum(
        (
            Decimal(str(line["total"])) for line in lines
            if line["line_type"] == "adjustment"
        ),
        Decimal("0"),
    )
    discount_total = invoice.discount_total if invoice else booking.discount_total
    display_subtotal = (
        room_charge + extra_bed_charge + additional_charge
        - discount_total + adjustment_total
    )
    snapshot = {
        "version": 2,
        "pdf_render_version": PDF_RENDER_VERSION,
        "receipt_number": payment.receipt_number if payment is not None else "",
        "invoice_number": invoice.invoice_number if invoice else payment.invoice_number,
        "payment_date": (
            (payment.paid_at or payment.created_at)
            if payment is not None else invoice.issued_at
        ).isoformat(),
        "provider": payment.provider if payment is not None else "",
        "provider_reference": payment.provider_reference if payment is not None else "",
        "currency": payment.currency if payment is not None else invoice.currency,
        "amount_paid": str(payment_amount),
        "refunded_amount": str(payment.refunded_amount if payment is not None else Decimal("0")),
        "remaining_balance": str(remaining),
        "booking": {
            "id": str(booking.id),
            "core_business_id": booking.hotel.core_business_id,
            "source": booking.source,
            "booking_code": booking.booking_code,
            "reservation_code": booking.reservation_code,
            "check_in": booking.check_in.isoformat(),
            "check_out": booking.check_out.isoformat(),
            "nights": booking.nights,
            "hotel_name": booking.hotel.name,
            "hotel_address": _hotel_address(booking.hotel),
            "hotel_phone": _hotel_phone(booking.hotel),
            "hotel_email": _hotel_email(booking.hotel),
            "hotel_cover_image_url": booking.hotel.cover_image_url,
            "rooms": list(grouped_rooms.values()),
        },
        "guest": {
            "name": primary_guest.name if primary_guest else booking.contact_name,
            "phone": (primary_guest.phone if primary_guest else "") or booking.contact_phone,
            "email": (primary_guest.email if primary_guest else "") or booking.contact_email,
            "billing_address": "",
        },
        "invoice": {
            "lines": lines,
            "charge_scope": invoice.charge_scope if invoice else (
                Invoice.ChargeScope.OTA if booking.source == booking.Source.OTA else Invoice.ChargeScope.PMS
            ),
            "service_charges": (invoice.charge_snapshot or {}).get("service_charges", []) if invoice else [],
            "tax_charges": (invoice.charge_snapshot or {}).get("taxes", []) if invoice else [],
            "room_charge_total": str(room_charge),
            "extra_bed_total": str(extra_bed_charge),
            "additional_charge_total": str(additional_charge),
            "subtotal": str(display_subtotal),
            "tax_total": str(invoice.tax_total if invoice else booking.tax_total),
            "discount_total": str(invoice.discount_total if invoice else booking.discount_total),
            "coupon_discounts": booking.coupon_discounts if invoice and invoice.coupon_discount_amount else [],
            "coupon_discount_amount": str(invoice.coupon_discount_amount if invoice else Decimal("0")),
            "invoice_total": str(invoice.total if invoice else booking.grand_total),
            "manual_adjustments": (
                (invoice.charge_snapshot or {}).get("manual_adjustments") or {}
            ) if invoice else {},
        },
        "issuer": {
            "name": (
                booking.hotel.name
                if is_pms
                else getattr(settings, "RECEIPT_ISSUER_NAME", "Visit 77 Company Limited")
            ),
            "address": (
                _hotel_address(booking.hotel)
                if is_pms
                else getattr(
                    settings,
                    "RECEIPT_ISSUER_ADDRESS",
                    "#10-06, Panchan Tower, Bargayar Street, San Chaung Tsp., Yangon, Myanmar. 11111",
                )
            ),
            "email": (
                _hotel_email(booking.hotel)
                if is_pms
                else getattr(settings, "RECEIPT_ISSUER_EMAIL", settings.DEFAULT_FROM_EMAIL)
            ),
            "phone": (
                _hotel_phone(booking.hotel)
                if is_pms
                else getattr(settings, "RECEIPT_ISSUER_PHONE", "(+95) 988 577 0011")
            ),
            "logo_url": booking.hotel.cover_image_url if is_pms else "",
            "branding": "hotel" if is_pms else "visit77",
            "footer_text": "Powered by Visit77" if is_pms else "",
        },
    }
    if booking.source == booking.Source.HOURLY:
        stay = booking.hourly_stay
        local_zone = ZoneInfo(booking.hotel.timezone or "Asia/Yangon")
        start = stay.start_at.astimezone(local_zone)
        end = stay.end_at.astimezone(local_zone)
        selections = stay.rate_snapshot.get("rooms") or [stay.rate_snapshot]
        label = {"day": "Day Stay", "night": "Night Stay", "hourly": "Hourly Stay"}[stay.rate_snapshot["rate_type"]]
        snapshot["booking"].update({
            "check_in": start.date().isoformat(),
            "check_out": end.date().isoformat(),
            "start_at": start.isoformat(),
            "end_at": end.isoformat(),
            "stay_type": stay.rate_snapshot["rate_type"],
            "duration_hours": stay.rate_snapshot["duration_hours"],
            "room_count": stay.quantity,
            "stay_period_text": f"{label}: {start:%Y-%m-%d %H:%M} - {end:%Y-%m-%d %H:%M}",
            "rooms": [{"room_type": row.get("room_type_name", stay.room_type.name),
                       "quantity": row["quantity"], "extra_beds": 0} for row in selections],
        })
    if payment is not None:
        snapshot["pending_charge_groups"] = _snapshot_json_value(
            pending_charge_groups or {}
        )
    return snapshot


def build_receipt_snapshot(payment, pending_charge_groups=None):
    """Capture immutable financial and booking data used by the receipt."""
    payment = Payment.objects.select_related("booking__hotel", "invoice").prefetch_related(
        "booking__guests", "booking__rooms__room_type", "invoice__lines", "invoice__receipts",
    ).get(pk=payment.pk)
    return _build_document_snapshot(
        booking=payment.booking,
        invoice=payment.invoice,
        payment=payment,
        pending_charge_groups=pending_charge_groups,
    )


def build_invoice_snapshot(invoice):
    """Build an invoice snapshot even when the invoice has no payment yet."""
    invoice = Invoice.objects.select_related("booking__hotel").prefetch_related(
        "booking__guests", "booking__rooms__room_type", "lines", "receipts",
    ).get(pk=invoice.pk)
    return _build_document_snapshot(
        booking=invoice.booking,
        invoice=invoice,
    )


def finalize_receipt_snapshot(payment, pending_charge_groups=None):
    if not payment.receipt_number or payment.receipt_snapshot:
        return payment
    payment.receipt_snapshot = build_receipt_snapshot(
        payment, pending_charge_groups=pending_charge_groups
    )
    payment.save(update_fields=["receipt_snapshot"])
    return payment


def _render_payment_document_pdf(snapshot, document_title, document_number):
    _register_document_fonts()
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, rightMargin=18 * mm, leftMargin=18 * mm,
        topMargin=12 * mm, bottomMargin=17 * mm,
    )
    styles = getSampleStyleSheet()
    small = ParagraphStyle("ReceiptSmall", parent=styles["BodyText"], fontSize=9, leading=14)
    small_bold = ParagraphStyle(
        "ReceiptSmallBold", parent=small, fontName="Helvetica-Bold",
    )
    title = ParagraphStyle("ReceiptTitle", parent=styles["Heading1"], fontSize=18, leading=22)
    center = ParagraphStyle("ReceiptCenter", parent=small, alignment=TA_CENTER)
    center_bold = ParagraphStyle(
        "ReceiptCenterBold", parent=center, fontName="Helvetica-Bold",
    )
    right = ParagraphStyle("ReceiptRight", parent=small, alignment=TA_RIGHT)
    right_bold = ParagraphStyle(
        "ReceiptRightBold", parent=right, fontName="Helvetica-Bold",
    )
    issuer_header = ParagraphStyle(
        "IssuerHeader", parent=small, fontSize=9.5, leading=15,
    )
    meta_value = ParagraphStyle("ReceiptMetaValue", parent=small)
    header_name_style = ParagraphStyle(
        "HeaderName", parent=styles["BodyText"], fontSize=14, leading=17,
        textColor=colors.HexColor("#172033"),
    )
    header_document_style = ParagraphStyle(
        "HeaderDocument", parent=styles["Heading1"], fontSize=16, leading=20,
        textColor=colors.black,
    )
    blue = colors.HexColor("#3039F5")
    border = colors.HexColor("#8190A8")
    pale = colors.HexColor("#EEF3F9")
    section_blue = colors.HexColor("#2563EB")
    currency = snapshot["currency"]
    issuer = snapshot["issuer"]
    booking = snapshot["booking"]
    guest = snapshot["guest"]
    invoice = snapshot["invoice"]
    is_pms = invoice.get("charge_scope", booking.get("source", "pms")) == "pms"
    if not is_pms:
        # OTA documents always use the approved Visit77 legal/company details,
        # including when rendering an older immutable payment snapshot.
        issuer = {
            **issuer,
            "name": "Visit 77 Company Limited",
            "address": "#10-06, Panchan Tower, Bargayar Street, San Chaung Tsp., Yangon, Myanmar. 11111",
            "email": "contact.myanmar@visit77.com",
            "phone": "(+95) 988 577 0011",
            "branding": "visit77",
        }
    payment_date = timezone.datetime.fromisoformat(snapshot["payment_date"]).strftime("%d %b %Y")

    story = []
    if issuer.get("branding") == "hotel":
        issuer_detail_lines = [
            f"<font size='14'><b>{escape(str(issuer['name']))}</b></font>",
        ] + [
            escape(item) for item in _contact_values(issuer.get("address"))
        ]
        issuer_emails = ", ".join(
            escape(item) for item in _contact_values(issuer.get("email"))
        )
        issuer_phones = ", ".join(
            escape(item) for item in _contact_values(issuer.get("phone"))
        )
        contact_parts = []
        if issuer_emails:
            contact_parts.append(
                f"<u><font color='#0066CC'>{issuer_emails}</font></u>"
            )
        if issuer_phones:
            contact_parts.append(issuer_phones)
        if contact_parts:
            issuer_detail_lines.append(", ".join(contact_parts))
    else:
        issuer_detail_lines = [
            f"<font size='16'><b>{escape(str(issuer['name']))}</b></font>",
            escape(str(issuer.get("address") or "")),
            (
                f"<u><font color='#0066CC'>{escape(str(issuer.get('email') or ''))}</font></u>, "
                f"{escape(str(issuer.get('phone') or ''))}"
            ),
        ]
    issuer_details = "<br/>".join(issuer_detail_lines)
    image_dir = Path(__file__).resolve().parents[1] / "static" / "booking" / "images"
    if issuer.get("branding") == "hotel":
        brand_content = _hotel_logo(issuer.get("logo_url")) or ""
    else:
        brand_content = Image(
            str(image_dir / "visit77-icon.png"),
            width=25 * mm,
            height=23.75 * mm,
        )
    identifier_label = "Reservation ID" if is_pms else "Booking ID"
    identifier_value = booking.get("booking_code")
    if is_pms:
        identifier_value = booking.get("reservation_code") or identifier_value
    header = Table([[
        brand_content,
        Paragraph(issuer_details, issuer_header),
    ]], colWidths=[29 * mm, 130 * mm])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2 * mm),
    ]))
    document_identity = Table([
        [Paragraph(f"<b>{escape(document_title)}</b>", header_document_style)],
        [Paragraph(escape(str(document_number)), small)],
    ], colWidths=[72 * mm], style=TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
    ]))
    document_meta = Table([
        [Paragraph(f"<b>{identifier_label}</b>", right), ":", Paragraph(escape(str(identifier_value)), meta_value)],
        [Paragraph("<b>Payment Date</b>", right), ":", Paragraph(payment_date, meta_value)],
    ], colWidths=[31 * mm, 3 * mm, 43 * mm], style=TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    story.extend([
        Spacer(1, 10 * mm),
        header,
        Spacer(1, 3 * mm),
        Table([[""]], colWidths=[159 * mm], rowHeights=[0.4], style=[
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#263142")),
        ]),
        Spacer(1, 8 * mm),
        Table([[document_identity, document_meta]], colWidths=[82 * mm, 77 * mm], style=TableStyle([
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ])),
    ])
    story.append(Spacer(1, 4 * mm))

    def section(title_text, rows, widths=(31 * mm, 3 * mm, 125 * mm)):
        data = [[Paragraph(f"<b>{title_text}</b>", center), "", ""]] + [
            [
                Paragraph(str(label) if label else " ", small),
                Paragraph(":" if label else " ", small),
                Paragraph(str(value) if value else (" " if not label else "-"), small),
            ] for label, value in rows
        ]
        table = Table(data, colWidths=list(widths), repeatRows=1)
        table.setStyle(TableStyle([
            ("SPAN", (0, 0), (-1, 0)), ("BACKGROUND", (0, 0), (-1, 0), pale),
            ("BOX", (0, 0), (-1, -1), 0.8, border), ("LINEBELOW", (0, 0), (-1, 0), 0.8, border),
            ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 2),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2), ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        story.extend([table, Spacer(1, 4 * mm)])

    detail_rows = [
        ("Guest Name", guest["name"]),
        ("Contact Phone", guest.get("phone", "")),
        ("Email Address", guest["email"]),
        ("", ""),
        ("Hotel Name", booking["hotel_name"]),
        ("Stay Period", booking.get("stay_period_text") or f"{booking['check_in']} - {booking['check_out']} ({booking['nights']} night(s))"),
        ("Contact Phone", booking.get("hotel_phone", "")),
        ("Email Address", booking.get("hotel_email", "")),
    ]
    section("GUEST &amp; HOTEL DETAILS", detail_rows)

    amount_rows = []
    centered_label_rows = set()
    section_ends = []
    section_title_rows = set()
    room_lines = [line for line in invoice["lines"] if line["line_type"] in {"room", "extra_bed"}]
    service_charge_lines = [
        line for line in invoice["lines"]
        if line["line_type"] == "invoice_service_charge"
        or (
            line["line_type"] in {"ota_other_charge", "invoice_other_charge"}
            and line["description"].strip().casefold() == "service charge"
        )
    ]
    adjustment_lines = [
        line for line in invoice["lines"]
        if line["line_type"] == "adjustment"
        or line["description"].strip().casefold() == "adjustment"
    ]
    additional_lines = [
        line for line in invoice["lines"]
        if line["line_type"] not in {"room", "extra_bed", "service_fee", "rounding"}
        and line not in service_charge_lines and line not in adjustment_lines
    ]
    if room_lines:
        amount_rows.append(("<font color='#2563EB'><b>ROOM CHARGES</b></font>", ""))
        section_title_rows.add(len(amount_rows))
        for line in room_lines:
            amount_rows.extend(_charge_display_rows(line, currency))
        room_total = Decimal(invoice["room_charge_total"]) + Decimal(invoice["extra_bed_total"])
    else:
        room_total = Decimal(invoice["room_charge_total"]) + Decimal(invoice["extra_bed_total"])
    service_only = any((line.get("metadata") or {}).get("stay_charge_id") for line in invoice["lines"])
    if not service_only:
        amount_rows.append(("<b>Total Room Charge</b>", f"<b>{_money(room_total, currency)}</b>"))
        section_ends.append(len(amount_rows))
    charge_heading = "CHARGE DESCRIPTION" if service_only else "ADDITIONAL CHARGES"
    amount_rows.append((f"<font color='#2563EB'><b>{charge_heading}</b></font>", ""))
    section_title_rows.add(len(amount_rows))
    if additional_lines:
        for line in additional_lines:
            amount_rows.extend(_charge_display_rows(line, currency))
    else:
        amount_rows.append(("-", "0"))
    section_ends.append(len(amount_rows) + 1)
    service_charge_total = sum(
        (Decimal(str(line["total"])) for line in service_charge_lines), Decimal("0"),
    )
    adjustment_total = sum(
        (Decimal(str(line["total"])) for line in adjustment_lines), Decimal("0"),
    )
    discount_total = Decimal(str(invoice["discount_total"]))
    if is_pms:
        total_charges = room_total + sum(
            (Decimal(str(line["total"])) for line in additional_lines),
            Decimal("0"),
        )
        display_subtotal = Decimal(str(invoice["subtotal"]))
        amount_rows.extend([
            ("<b>Total Charges</b>", f"<b>{_money(total_charges, currency)}</b>"),
            ("Discount", f"-{_money(discount_total, currency)}" if discount_total else "0"),
            ("Adjustment", (
                ("+" if adjustment_total > 0 else "-") + _money(abs(adjustment_total), currency)
                if service_only and adjustment_total else _money(adjustment_total, currency) if adjustment_total else "0"
            )),
        ])
    else:
        # OTA documents have no Total Charges/discount/adjustment section.
        display_subtotal = Decimal(str(invoice["subtotal"]))
        section_ends.pop()
    section_ends.append(len(amount_rows) + 1)
    amount_rows.append(("<b>Subtotal</b>", f"<b>{_money(display_subtotal, currency)}</b>"))
    service_charge_rules = invoice.get("service_charges") or []
    for line in service_charge_lines:
        metadata = line.get("metadata") or {}
        charge_index = metadata.get("charge_index")
        rule = (
            service_charge_rules[charge_index]
            if isinstance(charge_index, int) and 0 <= charge_index < len(service_charge_rules)
            else next((item for item in service_charge_rules if item.get("title") == line["description"]), {})
        )
        mode_suffix = (
            f" ({_percentage_label(rule.get('value'))}%)"
            if rule.get("mode") == "percentage"
            else " (fixed amount)" if rule.get("mode") == "fixed"
            else ""
        )
        amount_rows.append((
            f"{escape(line['description'])}{mode_suffix}",
            _money(line["total"], currency),
        ))
    if is_pms and not service_charge_lines:
        amount_rows.append(("Service Charge", "0"))
    tax_charges = invoice.get("tax_charges") or []
    for charge in tax_charges:
        if charge["mode"] == "do_not_show":
            continue
        mode_suffix = (
            f" ({_percentage_label(charge.get('value'))}%)"
            if charge["mode"] == "percentage"
            else " (fixed amount)" if charge["mode"] == "fixed"
            else ""
        )
        amount_rows.append((
            f"{escape(charge['title'])}{mode_suffix}",
            "Included" if charge["mode"] == "included" else _money(charge["amount"], currency),
        ))
    if is_pms and not tax_charges:
        amount_rows.append((
            "Tax",
            _money(invoice["tax_total"], currency) if Decimal(invoice["tax_total"]) else "Included",
        ))
    if not is_pms and not service_charge_lines and not any(
        charge["mode"] != "do_not_show" for charge in tax_charges
    ):
        amount_rows.append(("-", "0"))
    section_ends.append(len(amount_rows) + 1)
    coupon_discount = Decimal(str(invoice.get("coupon_discount_amount") or 0))
    invoice_total = Decimal(str(invoice["invoice_total"]))
    grand_total = invoice_total + coupon_discount
    centered_label_rows.add(len(amount_rows))
    amount_rows.append(
        ("<b>Grand Total</b>", f"<b>{_money(grand_total, currency)}</b>"),
    )
    if coupon_discount:
        coupons = invoice.get("coupon_discounts") or [{"name": "Coupon Discount", "amount": coupon_discount}]
        for coupon in coupons:
            centered_label_rows.add(len(amount_rows))
            amount_rows.append((
                f'<font color="#FF0000"><b>{escape(coupon["name"])} (Visit 77)</b></font>',
                f'<font color="#FF0000"><b>{_money(coupon["amount"], currency)}</b></font>',
            ))
        centered_label_rows.add(len(amount_rows))
        amount_rows.append((
            "<b>Grand Total (Coupon Discount)</b>",
            f"<b>{_money(invoice_total, currency)}</b>",
        ))
    remaining_balance = Decimal(str(snapshot["remaining_balance"]))
    paid_total = max(invoice_total - remaining_balance, Decimal("0"))
    # Labels describe whether any payment has been applied to this document.
    # Receipt amount_paid is the current payment, while paid_total includes prior payments.
    has_payment = paid_total > 0 or Decimal(str(snapshot.get("amount_paid") or 0)) > 0
    balance_label = "Remaining Balance" if has_payment else "Amount Due"
    if document_title == "Invoice":
        for row in (
            ("<b>Amount Paid</b>", f"<b>{_money(paid_total, currency)}</b>"),
            (f"<b>{balance_label}</b>", f"<b>{_money(remaining_balance, currency)}</b>"),
        ):
            centered_label_rows.add(len(amount_rows))
            amount_rows.append(row)
    else:
        for row in (
            ("<b>Amount Paid</b>", f"<b>{_money(snapshot['amount_paid'], currency)}</b>"),
            (f"<b>{balance_label}</b>", f"<b>{_money(snapshot['remaining_balance'], currency)}</b>"),
        ):
            centered_label_rows.add(len(amount_rows))
            amount_rows.append(row)
    rendered_amount_rows = []
    for index, (label, amount) in enumerate(amount_rows):
        table_row = index + 1
        emphasized = table_row in section_ends or "<b>" in label
        label_style = (
            center_bold if index in centered_label_rows and emphasized
            else center if index in centered_label_rows
            else small_bold if emphasized
            else small
        )
        amount_style = right_bold if table_row in section_ends or "<b>" in amount else right
        rendered_amount_rows.append([
            Paragraph(label, label_style),
            Paragraph(amount, amount_style),
        ])
    amount_table = Table(
        [[Paragraph("DESCRIPTION", center_bold), Paragraph("AMOUNT", center_bold)]]
        + rendered_amount_rows,
        colWidths=[114 * mm, 45 * mm], repeatRows=1,
    )
    amount_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), pale), ("GRID", (0, 0), (-1, 0), 0.8, border),
        ("BOX", (0, 0), (-1, -1), 0.8, border), ("LINEBEFORE", (1, 0), (1, -1), 0.8, border),
        *(("BACKGROUND", (0, row), (-1, row), pale) for row in section_ends),
        *(("TEXTCOLOR", (0, row), (0, row), section_blue) for row in section_title_rows),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, 0), 5),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
        ("TOPPADDING", (0, 1), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 3),
        ("LEFTPADDING", (0, 1), (0, -1), 6),
        ("RIGHTPADDING", (1, 1), (1, -1), 6),
        *(("TOPPADDING", (0, row), (-1, row), 8) for row in section_title_rows),
        *(("BOTTOMPADDING", (0, row), (-1, row), 4) for row in section_title_rows),
        *(("TOPPADDING", (0, row), (-1, row), 6) for row in section_ends),
        *(("BOTTOMPADDING", (0, row), (-1, row), 6) for row in section_ends),
    ]))
    story.append(amount_table)

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFillColor(blue)
        canvas.rect(
            -0.5 * mm,
            A4[1] - (1.8 * mm),
            A4[0] + (1 * mm),
            2 * mm,
            stroke=0,
            fill=1,
        )
        canvas.setFont("Helvetica", 8)
        footer_y = 9 * mm
        canvas.setStrokeColor(colors.HexColor("#D9E0EA"))
        canvas.setLineWidth(0.5)
        canvas.line(18 * mm, footer_y + 5 * mm, A4[0] - 18 * mm, footer_y + 5 * mm)
        if is_pms and issuer.get("footer_text"):
            # Keep the complete brand phrase available to PDF text extraction
            # while the visible footer uses the official icon and wordmark assets.
            canvas.setFillColor(colors.white)
            canvas.drawString(18 * mm, footer_y, "Powered by Visit77")
            canvas.setFillColor(colors.black)
            canvas.drawString(18 * mm, footer_y, "Powered by")
            canvas.drawImage(
                str(image_dir / "visit77-icon.png"),
                38 * mm, footer_y - (0.9 * mm),
                width=4.53 * mm, height=4.3 * mm,
                preserveAspectRatio=True, mask="auto",
            )
            canvas.drawImage(
                str(image_dir / "visit77-logo.png"),
                43.5 * mm, footer_y - (0.9 * mm),
                width=(4.3 * (1340 / 403)) * mm, height=4.3 * mm,
                preserveAspectRatio=True, mask="auto",
            )
        canvas.setFillColor(colors.black)
        canvas.drawRightString(A4[0] - 18 * mm, footer_y, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def render_receipt_pdf(snapshot):
    return _render_payment_document_pdf(snapshot, "Receipt", snapshot["receipt_number"])


def render_invoice_pdf(snapshot):
    return _render_payment_document_pdf(snapshot, "Invoice", snapshot["invoice_number"])


@transaction.atomic
def ensure_receipt_pdf(payment):
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    if (
        payment.receipt_pdf
        and (payment.receipt_snapshot or {}).get("pdf_render_version") == PDF_RENDER_VERSION
    ):
        return payment
    if not payment.receipt_number:
        raise ValueError("A receipt PDF can only be generated for a completed payment.")
    finalize_receipt_snapshot(payment)
    receipt_snapshot = dict(payment.receipt_snapshot or {})
    receipt_snapshot["pdf_render_version"] = PDF_RENDER_VERSION
    receipt_snapshot["booking"] = {
        **receipt_snapshot["booking"],
        "hotel_phone": _hotel_phone(payment.booking.hotel),
    }
    pdf_bytes = render_receipt_pdf(receipt_snapshot)
    if payment.receipt_pdf:
        payment.receipt_pdf.delete(save=False)
    payment.receipt_pdf.save(
        f"{payment.receipt_number}.pdf",
        ContentFile(pdf_bytes),
        save=False,
    )
    payment.receipt_snapshot = receipt_snapshot
    payment.receipt_pdf_generated_at = timezone.now()
    payment.save(update_fields=[
        "receipt_pdf", "receipt_snapshot", "receipt_pdf_generated_at",
    ])
    return payment
