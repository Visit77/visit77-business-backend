"""Shared OTA charge arithmetic and descriptions for hourly selections."""
from decimal import Decimal
from booking.booking_services.invoice_charges import calculate_invoice_charges, charge_totals
from booking.money_display import format_money, round_mmk


def price_summary(hotel, rows, *, guest_count=1):
    currency=rows[0]['currency']
    room_total=sum((Decimal(str(row['room_total'])) for row in rows),Decimal('0'))
    quantity=sum(row['quantity'] for row in rows)
    snapshot=calculate_invoice_charges(hotel.ota_invoice_charges,room_total,
        nights=1,room_count=quantity,guest_count=max(guest_count,1))
    service,tax=charge_totals(snapshot)
    total=round_mmk(room_total+service+tax,currency)
    summary=[{'type':'room','room_type_id':row['room_type_id'],'label':room_summary_label(row),
              'quantity':row['quantity'],'amount':row['room_total'],
              'formatted_amount':format_money(row['room_total'],currency)} for row in rows]
    for category,kind in [('service_charges','service_charge'),('taxes','tax')]:
        summary.extend({'type':kind,'label':charge['title'],'amount':Decimal(charge['amount']),
                        'formatted_amount':format_money(charge['amount'],currency)}
                       for charge in snapshot[category] if Decimal(charge['amount']))
    return {'quantity':quantity,'room_total':room_total,'service_charge_total':service,'tax_total':tax,
        'invoice_charges':snapshot,'grand_total':total,'payable_total':total,
        'summary_items':summary,'summary_text':f'{quantity} Room(s) x {rows[0]["rate_type"].title()} Stay',
        'formatted_room_total':format_money(room_total,currency),'formatted_grand_total':format_money(total,currency)}


def room_description(room_type, payload):
    kind={'day':'Day Stay','night':'Night Stay','hourly':'Hourly Stay'}[payload['rate_type']]
    return f'{room_type.name} / {kind} / {payload["start_at"]} – {payload["end_at"]}'


def room_summary_label(row):
    if row['rate_type'] == 'hourly':
        hours = format(Decimal(str(row['duration_hours'])).normalize(), 'f')
        stay = f'{hours} hrs'
    else:
        stay = {'day': 'Day Stay', 'night': 'Night Stay'}[row['rate_type']]
    return f"{row['quantity']} x {stay} ({row['room_type_name']})"


def room_charge_description(row):
    kind = row.get('rate_type')
    if kind not in {'hourly', 'day', 'night'} or row.get('line_type', 'room') not in {'room', 'hourly_room'}:
        return None
    if kind == 'hourly':
        duration = row.get('duration_hours')
        if duration is None:
            from datetime import datetime
            if not row.get('start_at') or not row.get('end_at'):
                return None
            duration = (datetime.fromisoformat(row['end_at']) - datetime.fromisoformat(row['start_at'])).total_seconds() / 3600
        hours = format(Decimal(str(duration)).normalize(), 'f')
        label = f'Hourly ({hours})'
    else:
        label = {'day': 'Day Stay', 'night': 'Night Stay'}[kind]
    quantity = format(Decimal(str(row['quantity'])).normalize(), 'f')
    price = format(Decimal(str(row['unit_price'])).normalize(), 'f')
    return f"{quantity} x {label} x {row['currency']} {price}"
