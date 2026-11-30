from decimal import Decimal
from io import BytesIO
from pathlib import Path
import re
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    CondPageBreak,
    Image,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from booking.booking_services.receipt import MYANMAR_TEXT_RE, Paragraph, _register_document_fonts
from booking.money_display import format_amount, format_money as _money

BLUE = colors.HexColor("#3039F5")
SECTION_BLUE = colors.HexColor("#2563EB")
DATE_BLUE = colors.HexColor("#AAB9CC")
GRID = colors.HexColor("#7E91AD")
LIGHT_GREY = colors.HexColor("#EEF3F9")


def _local_datetime(remittance, value):
    try:
        hotel_tz = ZoneInfo(remittance.hotel.timezone or "Asia/Yangon")
    except ZoneInfoNotFoundError:
        hotel_tz = ZoneInfo("Asia/Yangon")
    return value.astimezone(hotel_tz)


def _merchant_details(hotel):
    snapshot = hotel.core_snapshot or {}
    verification = snapshot.get("merchant_verification") or {}
    if not isinstance(verification, dict):
        verification = {}

    def pick(*keys):
        for key in keys:
            value = verification.get(key) or snapshot.get(key)
            if value not in (None, "", []):
                return str(value)
        return "-"

    return [
        ("Hotel Name", hotel.name or "-"),
        ("Contact Phone", hotel.phone or pick("phone", "phone_no")),
        ("Email", pick("email", "business_email", "contact_email")),
        ("Address", hotel.address or pick("address", "address_info")),
        ("Payment Account Number", pick(
            "payment_account_number", "bank_account_number", "account_number",
            "mobile_wallet_account", "mobile_wallet_number",
        )),
        ("Beneficiary Name", pick(
            "bank_account_name", "beneficiary_name", "account_name", "account_holder_name",
        )),
        ("Bank / Mobile Wallet Name", pick(
            "bank_or_mobile_wallet_name", "bank_name", "wallet_name",
            "payment_provider_name",
        )),
        ("Branch", pick("branch", "bank_branch", "branch_name")),
    ]


def _paragraph(text, style):
    text = str(text or "-")
    content = escape(text)
    if MYANMAR_TEXT_RE.search(text):
        # The Myanmar font lacks Latin glyphs. Keep Latin runs in the original
        # font while the shared paragraph renderer shapes the Myanmar runs.
        runs = re.split(f"({MYANMAR_TEXT_RE.pattern}+)", text)
        content = "".join(
            escape(run) if MYANMAR_TEXT_RE.search(run)
            else f'<font name="{style.fontName}">{escape(run)}</font>'
            for run in runs if run
        )
    return Paragraph(content.replace("\n", "<br/>"), style)


def _section_header(title, width, style):
    table = Table([[_paragraph(title, style)]], colWidths=[width])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), LIGHT_GREY),
        ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#999999")),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    return table


def _item_sections(remittance, normal, bold, small):
    items = list(
        remittance.items.select_related("booking", "ledger_entry")
        .order_by("-ledger_entry__effective_at", "-id")
    )
    refunds = {}
    for item in items:
        if item.item_type == "refund":
            refunds[item.ledger_entry.payment_id] = (
                refunds.get(item.ledger_entry.payment_id, Decimal("0"))
                + item.refund_amount
            )

    definitions = (("booking_collection", "Booking Collection"),)
    collection_payment_ids = {
        item.ledger_entry.payment_id
        for item in items
        if item.item_type in {"booking_collection", "held_release"}
    }
    sections = []
    for item_type, label in definitions:
        rows = [item for item in items if item.item_type == item_type]
        if item_type == "booking_collection":
            rows.extend(
                item for item in items
                if item.item_type == "refund"
                and item.ledger_entry.payment_id not in collection_payment_ids
            )
        rows.sort(key=lambda item: item.ledger_entry.effective_at, reverse=True)
        if not rows:
            continue
        section_label = ParagraphStyle(
            f"RemittanceItemSection-{item_type}", parent=bold,
            textColor=SECTION_BLUE, fontSize=9.5, leading=13,
        )
        data = [[
            _paragraph("Time", bold),
            _paragraph("Booking ID", bold),
            _paragraph("Check-in\nCheck-out", bold),
            _paragraph(f"Amount\n{remittance.currency}", bold),
            _paragraph(f"Refund\n{remittance.currency}", bold),
            _paragraph("Note", bold),
        ]]
        row_styles = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#D5DDE8")),
            ("ALIGN", (0, 0), (-1, 0), "CENTER"),
        ]
        current_date = None
        table_row = 1
        for item in rows:
            effective = _local_datetime(remittance, item.ledger_entry.effective_at)
            if effective.date() != current_date:
                current_date = effective.date()
                data.append([_paragraph(current_date.strftime("%d.%m.%Y"), bold), "", "", "", "", ""])
                row_styles.extend([
                    ("SPAN", (0, table_row), (-1, table_row)),
                    ("BACKGROUND", (0, table_row), (-1, table_row), DATE_BLUE),
                    ("NOSPLIT", (0, table_row), (-1, table_row + 1)),
                ])
                table_row += 1
            refund = refunds.get(item.ledger_entry.payment_id, Decimal("0"))
            data.append([
                _paragraph(effective.strftime("%H:%M"), small),
                _paragraph(item.booking.booking_code, small),
                _paragraph(
                    f"{item.booking.check_in:%d.%m.%Y}\n{item.booking.check_out:%d.%m.%Y}",
                    small,
                ),
                _paragraph(format_amount(item.gross_amount, remittance.currency), small),
                _paragraph(format_amount(refund, remittance.currency) if refund else "-", small),
                _paragraph(item.booking.hotel_ota_remittance_note or "-", small),
            ])
            table_row += 1
        widths = [16 * mm, 36 * mm, 30 * mm, 27 * mm, 25 * mm, 32 * mm]
        table = Table(data, colWidths=widths, repeatRows=1)
        table.setStyle(TableStyle([
            ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("TEXTCOLOR", (0, 0), (-1, -1), colors.black),
            ("BOX", (0, 0), (-1, -1), 0.8, GRID),
            ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#BBBBBB")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            *row_styles,
        ]))
        heading = _paragraph(label.upper(), section_label)
        _, heading_height = heading.wrap(166 * mm, 0)
        first_rows = Table(data[:3], colWidths=widths, style=TableStyle([
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("SPAN", (0, 1), (-1, 1)),
        ]))
        _, minimum_table_height = first_rows.wrap(166 * mm, 0)
        sections.extend([
            CondPageBreak(8 * mm + heading_height + minimum_table_height),
            Spacer(1, 6 * mm), heading, Spacer(1, 2 * mm), table,
        ])
    return sections


def render_remittance_statement_pdf(remittance):
    _register_document_fonts()
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=12 * mm,
        bottomMargin=17 * mm,
        title=f"Remittance {remittance.reference}",
    )
    styles = getSampleStyleSheet()
    normal = ParagraphStyle(
        "RemittanceNormal", parent=styles["BodyText"], fontName="Helvetica",
        fontSize=8.5, leading=12,
    )
    small = ParagraphStyle(
        "RemittanceSmall", parent=normal, fontSize=7.5, leading=10,
    )
    bold = ParagraphStyle(
        "RemittanceBold", parent=normal, fontName="Helvetica-Bold",
    )
    title = ParagraphStyle(
        "RemittanceTitle", parent=bold, fontSize=15, leading=18,
    )
    right = ParagraphStyle("RemittanceRight", parent=normal, alignment=TA_RIGHT)
    center = ParagraphStyle("RemittanceCenter", parent=bold, alignment=TA_CENTER)
    issuer_header = ParagraphStyle(
        "RemittanceIssuerHeader", parent=normal, fontSize=9.5, leading=15,
    )
    issuer_name = ParagraphStyle(
        "RemittanceIssuerName", parent=issuer_header,
        fontName="Helvetica-Bold", fontSize=16, leading=18,
    )

    story = []
    image_dir = Path(__file__).resolve().parents[1] / "static" / "booking" / "images"
    logo = Image(str(image_dir / "visit77-icon.png"), width=25 * mm, height=23.75 * mm)
    issuer = Table(
        [
            [Paragraph("Visit 77 Company Limited", issuer_name)],
            [Paragraph(
                "#10-06, Panchan Tower, Bargayar Street, San Chaung Tsp., "
                "Yangon, Myanmar. 11111",
                issuer_header,
            )],
            [Paragraph(
                "<u><font color='#0066CC'>contact.myanmar@visit77.com</font></u>, "
                "(+95) 988 577 0011",
                issuer_header,
            )],
        ],
        colWidths=[137 * mm],
        style=TableStyle([
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]),
    )
    header = Table([[logo, issuer]], colWidths=[29 * mm, 137 * mm])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
    ]))
    story.extend([Spacer(1, 10 * mm), header, Spacer(1, 3 * mm)])
    rule = Table([[""]], colWidths=[166 * mm], rowHeights=[0.4])
    rule.setStyle(TableStyle([(
        "BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#263142"),
    )]))
    story.extend([rule, Spacer(1, 8 * mm)])

    statement_date = remittance.created_at
    meta = Table([
        [
            _paragraph("Remittance", title),
            _paragraph("Statement Date", bold),
            _paragraph(":", bold),
            _paragraph(statement_date.strftime("%d %b %Y"), normal),
        ],
        [
            _paragraph(remittance.reference, bold),
            _paragraph("Payout Period Covered", bold),
            _paragraph(":", bold),
            _paragraph(
                f"{remittance.period_from:%d %b %Y} - {remittance.period_to:%d %b %Y}",
                normal,
            ),
        ],
    ], colWidths=[76 * mm, 42 * mm, 5 * mm, 43 * mm])
    meta.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("LEFTPADDING", (2, 0), (2, -1), 0),
        ("RIGHTPADDING", (2, 0), (2, -1), 0),
    ]))
    story.extend([meta, Spacer(1, 5 * mm)])

    story.append(_section_header("HOTEL DETAILS", 166 * mm, center))
    hotel_rows = [[_paragraph(label, normal), _paragraph(value, normal)] for label, value in _merchant_details(remittance.hotel)]
    hotel_table = Table(hotel_rows, colWidths=[50 * mm, 116 * mm])
    hotel_table.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#999999")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.extend([hotel_table, Spacer(1, 3 * mm)])

    available = remittance.net_remittance_amount - remittance.adjustment_amount
    adjustment_sign = "+" if remittance.adjustment_amount >= 0 else "-"
    collection_tax = remittance.tax_amount
    if remittance.released_held_funds_amount:
        collection_tax -= sum(
            (item.tax_amount for item in remittance.items.filter(item_type="held_release")),
            Decimal("0"),
        )
    summary_rows = [
        ("Total Gross of Booking Collection", remittance.gross_booking_amount),
        ("Tax", collection_tax),
        ("Booking Collection (Exclude Tax)", remittance.gross_booking_amount - collection_tax),
        ("Commission", remittance.commission_amount),
    ]
    payment_data = [[_paragraph(label, normal), _paragraph(_money(value, remittance.currency), right)] for label, value in summary_rows]
    payment_data.extend([
        [_paragraph("Available", bold), _paragraph(_money(available, remittance.currency), right)],
        [_paragraph("Adjustment", normal), _paragraph(
            f"{adjustment_sign} {_money(abs(remittance.adjustment_amount), remittance.currency)}", right,
        )],
        [_paragraph("Net Payout", bold), _paragraph(_money(remittance.net_remittance_amount, remittance.currency), right)],
    ])
    story.append(_section_header("PAYMENT SUMMARY", 166 * mm, center))
    payment_table = Table(payment_data, colWidths=[105 * mm, 61 * mm])
    payment_table.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#999999")),
        ("BACKGROUND", (0, 4), (-1, 4), LIGHT_GREY),
        ("BACKGROUND", (0, 6), (-1, 6), LIGHT_GREY),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(payment_table)
    if remittance.adjustment_note:
        story.extend([
            Spacer(1, 3 * mm),
            _paragraph(f"Adjustment Note: {remittance.adjustment_note}", normal),
        ])

    item_sections = _item_sections(remittance, normal, bold, small)
    if item_sections:
        story.extend(item_sections)

    def decorate_page(canvas, document):
        canvas.saveState()
        canvas.setFillColor(BLUE)
        canvas.rect(
            -0.5 * mm, A4[1] - (1.8 * mm), A4[0] + (1 * mm), 2 * mm,
            stroke=0, fill=1,
        )
        footer_y = 9 * mm
        canvas.setStrokeColor(colors.HexColor("#D9E0EA"))
        canvas.setLineWidth(0.5)
        canvas.line(18 * mm, footer_y + 5 * mm, A4[0] - 18 * mm, footer_y + 5 * mm)
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.black)
        canvas.drawRightString(A4[0] - 18 * mm, footer_y, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=decorate_page, onLaterPages=decorate_page)
    return buffer.getvalue()
